"""Pure shadow placement preview. All measurements and eligibility are supplied by the local sampler."""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from functools import lru_cache

import numpy as np
import pandas as pd

from ..compute_pool import MIB, _Reservation, _pending_bytes
from ..data.resample import trading_day_bounds
from .runner import _expected

SHA_KEYS = ("code_sha256", "sheet_sha256", "deps_sha256")


def policy():
    from ..data.config import _load
    result = _load("shadow_placement.yaml")
    if (result["status"] != "建議值，未裁定" or type(result["execution_enabled"]) is not bool
            or any(type(v) not in (float, int) or not math.isfinite(v) or v <= 0
                   for k, v in result.items() if k not in {"revision", "status", "execution_enabled"})
            or not 0 < result["disk_reserve_fraction"] < 1 or not 0 < result["control_availability"] <= 1
            or not result["cpu_limit_pct"] <= 100):
        raise ValueError("影子分派建議值有誤")
    return result


def revision(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def epoch(value):
    if not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return t.timestamp() if t.tzinfo is not None else None
    except (ValueError, OSError, OverflowError):
        return None


def fresh(at, now, cfg):
    return type(at) in (int, float) and 0 <= now - at <= cfg["fresh_s"]


def p95(values):
    return float(np.percentile(values, 95, method="higher")) if values else None


def number(v, lo=0, hi=float("inf")):
    return type(v) in (float, int) and math.isfinite(v) and lo <= v <= hi


@lru_cache(maxsize=64)
def _calendar(end_minute, session_json, closures_json, days):
    """Return open M1 start epochs, respecting NY DST, intraday breaks and the exact source's closures."""
    end = pd.Timestamp(end_minute, unit="s", tz="UTC")
    minutes = pd.date_range(end - pd.Timedelta(days=days * 3 + 10), end, freq="min")
    closures = [(pd.Timestamp(a), pd.Timestamp(b)) for a, b in json.loads(closures_json)]
    opens = minutes[_expected(minutes, json.loads(session_json), closures)]
    minutes = opens.as_unit("s").asi8
    starts, _ = trading_day_bounds(pd.Series(opens))
    sessions = starts.dt.as_unit("s").array.asi8
    recent_days = np.unique(sessions)[-days:]
    window = minutes[np.isin(sessions, recent_days)]
    day_at = {int(t): int(d) for t, d in zip(window, sessions[-len(window):])}
    return minutes, window, day_at


def trading_history(candidate, now, cfg):
    # A quote timestamp names the minute's start. Its completed bar is due after close plus grace.
    return _calendar(int(now // 60 * 60), json.dumps(candidate["session"], sort_keys=True),
                     json.dumps(candidate.get("closures", [])), cfg["history_open_days"])


def _market(sample, candidate, expected, cfg):
    allowed_sources = (
        {candidate["source"], *(candidate.get("served_sources") or ())}
        if candidate["quote_kind"] == "master"
        else {candidate["source"]}
    )
    for q in (sample.get("placement") or {}).get("quotes", []):
        if (q.get("source") not in allowed_sources
                or (q.get("symbol"), q.get("kind")) != (candidate["symbol"], candidate["quote_kind"])):
            continue
        if candidate["quote_kind"] == "master" and q.get("policy") != candidate.get("policy_sha256"):
            continue
        if not fresh(epoch(q.get("at")), sample["at"], cfg):
            continue
        bar = epoch(q.get("bar"))
        if epoch(q.get("gap_at")) == expected:
            continue
        if (expected is not None and bar is not None and bar >= expected
                and bar <= sample["at"] and q.get("gaps") == 0):
            return True
    return False


def _history(samples, candidate, now, cfg):
    """Every expected open sampling slot has a denominator, including intervals with no report."""
    calendar, opening, day_at = trading_history(candidate, now, cfg)
    interval = cfg["sample_s"]
    if not len(opening):
        return {"history_ok": False, "gap_minutes": None, "longest_s": None, "availability": None,
                "outage_s": None, "market_ok": False, "recent_gaps": None}
    times = np.arange(int(opening[0] // interval * interval), int(now // interval * interval) + 1, interval)
    opens = np.isin(times // 60 * 60, opening)
    times = times[opens]
    if not len(times):
        return {"history_ok": False, "gap_minutes": None, "longest_s": None,
                "availability": None, "outage_s": None, "market_ok": False, "recent_gaps": None}
    source = {int(s["at"] // interval): s for s in samples}
    control = np.zeros(len(times), dtype=bool)
    gaps = np.ones(len(times), dtype=bool)
    due_indices = np.searchsorted(calendar, times - 60 - cfg["bar_grace_s"], side="right") - 1
    known = np.zeros(len(times), dtype=bool)
    previous = None
    for i, t in enumerate(times):
        measured = source.get(int(t // interval))
        if measured:
            previous = measured
        # A late polling tick within the freshness allowance is not itself
        # a lost control connection. Never bridge an unobserved market bar.
        if previous and (measured or 0 <= t - previous["at"] <= cfg["fresh_s"]):
            control[i] = previous.get("linked") is True
            if previous.get("quote_known") and due_indices[i] >= 0:
                market_ok = _market(previous, candidate, int(calendar[due_indices[i]]), cfg)
                known[i] = market_ok or bool(measured)
                gaps[i] = not market_ok
    # Market observations during control loss are unknown, not a proven market outage.
    detected = gaps & known
    recent_count = max(1, int(cfg["gap_free_open_hours"] * 3600 // interval))
    current_due = np.searchsorted(calendar, now - 60 - cfg["bar_grace_s"], side="right") - 1
    current = samples[-1]
    after = np.diff(np.r_[False, ~control, False].astype(int))
    spans = np.where(after < 0)[0] - np.where(after > 0)[0]
    dates = {day_at[int(t//60*60)] for t in times[known]}
    return {"history_ok": bool(len(dates) >= cfg["history_open_days"] and samples[0]["at"] <= times[0] + interval),
            "gap_minutes": int(len(set(times[detected] // 60))),
            "recent_gaps": int(len(set(times[-recent_count:][detected[-recent_count:]] // 60))),
            "recent_unknown": not known[-recent_count:].all(),
            "availability": float(control.mean()), "longest_s": int(max(spans, default=0) * interval),
            "outage_s": int((~control).sum() * interval),
            "market_ok": bool(current_due >= 0 and _market(current, candidate, int(calendar[current_due]), cfg))}


def _cpu(samples, now, cfg):
    recent = [s for s in samples if 0 <= now - s["at"] <= cfg["cpu_window_min"] * 60]
    measured = [s["cpu_pct"] for s in recent if number(s.get("cpu_pct"), 0, 100)]
    if (not recent or not number(recent[-1].get("cpu_pct"), 0, 100)
            or len(measured) < max(2, math.floor(cfg["cpu_window_min"] * 60 / cfg["fresh_s"]))):
        return None
    return p95(measured)


def _costs(samples, candidate, day_at, cfg):
    key = tuple(candidate.get(k) for k in ("symbol", "timeframe", "warmup_days", "deps_sha256"))
    costs = []
    dates = set()
    for sample in samples:
        d = day_at.get(int(sample["at"] // 60 * 60))
        if d is None or not sample.get("quote_known"):
            continue
        for work in (sample.get("placement") or {}).get("pipelines", []):
            if (work.get("state") == "running"
                    and tuple(work.get(k) for k in ("symbol", "timeframe", "warmup_days", "deps_sha256")) == key):
                costs.append(work)
                dates.add(d)
    cpu = p95([w["cpu_pct"] for w in costs if number(w.get("cpu_pct"), 0, 100)])
    peak = p95([w["memory_mib"] for w in costs if number(w.get("memory_mib"))])
    ledger = max([candidate.get("ledger_mib", 0), *[w["ledger_mib"] for w in costs if number(w.get("ledger_mib"))]])
    memory = candidate["unit_mib"]
    if len(dates) >= cfg["profile_open_days"] and peak is not None:
        memory = max(memory, math.ceil(peak * cfg["memory_peak_factor"]))
    return cpu, memory, ledger


def _growth(samples, day_at, interval):
    """Use measured consumption on each real volume. A decrease from another application is conservative.

    Only adjacent, well-covered one-hour windows qualify. The first/last data point cannot bridge an outage.
    """
    buckets = {}
    for sample in samples:
        trading_day = day_at.get(int(sample["at"] // 60 * 60))
        if trading_day is None or not sample.get("quote_known"):
            continue
        for vol in (sample.get("placement") or {}).get("volumes", []):
            if number(vol.get("free_mib")):
                buckets.setdefault((vol["id"], trading_day, int(sample["at"] // 3600)), []).append((sample["at"], vol["free_mib"]))
    growth, observed = {}, {}
    for (vid, trading_day, _hour), points in buckets.items():
        elapsed = points[-1][0] - points[0][0]
        if (elapsed < 3600 - 2 * interval or elapsed <= 0 or
                any(t2 - t1 > 2 * interval for (t1, _), (t2, _) in zip(points, points[1:]))):
            continue
        # Accumulate positive deltas. A cleanup must not cancel concurrent outbox growth.
        used = sum(max(0, a - b) for (_, a), (_, b) in zip(points, points[1:]))
        growth.setdefault(vid, []).append(used * 3600 / elapsed)
        observed.setdefault(vid, set()).add(trading_day)
    return {vid: (p95(vals), len(observed[vid])) for vid, vals in growth.items()}


def active_holds(reservations, now):
    return [r for r in reservations if r.get("state") in ("reserved", "unconfirmed") and
            (r["state"] == "unconfirmed" or now < r["expires_at"])]


def evaluate_station(host, samples, candidate, reservations, now, cfg, multiple_offline):
    row = {"host": host, "reasons": [], "margins": {}, "volumes": [], "pipeline_count": 0}
    reasons = row["reasons"]
    if not samples:
        reasons.append("尚無工作站量測")
        return row
    cur = samples[-1]
    p = cur.get("placement") or {}
    stamps = [cur.get("checked_at"), epoch(p.get("edge_at")), epoch(p.get("lane_at"))]
    row["valid_until"] = min(stamps) + cfg["fresh_s"] if all(number(v) for v in stamps) else None
    overload_start = now - cfg["overload_minutes"] * 60
    sustained = [s for s in samples if s["at"] >= overload_start - cfg["sample_s"]]
    row["overload"] = bool(sustained and sustained[0]["at"] <= overload_start
        and fresh(cur.get("checked_at"), now, cfg)
        and all(number(s.get("cpu_pct"), cfg["overload_pct"], 100) for s in sustained)
        and all(b["at"] - a["at"] <= cfg["fresh_s"] for a, b in zip(sustained, sustained[1:])))
    row.update(sample_at=cur["at"], measured_at=cur.get("checked_at"), last_merge=cur.get("last_merge"),
               reported_at=epoch(p.get("edge_at")), research_slots=cur.get("research_slots"),
               cpu_p95=_cpu(samples, now, cfg), physical_mib=cur.get("total_mib"), available_mib=cur.get("free_mib"))
    if multiple_offline:
        reasons.append("多個工作站同時失聯，等待總台恢復連線")
    if not cur.get("enabled") or not cur.get("accepting") or not cur.get("admitted"):
        reasons.append("工作站尚未啟用、未接收或可用資源未獲確認")
    if (not cur.get("linked") or not fresh(cur.get("checked_at"), now, cfg)
            or not fresh(epoch(p.get("edge_at")), now, cfg) or not fresh(epoch(p.get("lane_at")), now, cfg)):
        reasons.append("工作站量測已過期或無法聯絡")
    if (not p.get("autonomous") or cur.get("deps_sha256") != candidate.get("deps_sha256")
            or p.get("engine") != candidate.get("engine")
            or any(not candidate.get(k) for k in (*SHA_KEYS, "engine", "version", "source", "timeframe"))):
        reasons.append("執行器、凍結版本或依賴尚未核對")
    for work in p.get("pipelines", []):
        if work.get("id") == candidate["pipeline"] and any(
                work.get(k) != candidate.get(k) for k in ("version", "symbol", "timeframe", *SHA_KEYS)):
            reasons.append("同名管道的版本、程式或規則單與凍結記錄不同")
    if candidate.get("external_required") and (
            not candidate.get("external_sha256") or not any(
                w.get("state") == "running" and w.get("external_sha256") == candidate["external_sha256"]
                for w in p.get("pipelines", []))):
        reasons.append("本機外部資料尚未核對")
    if p.get("maintenance") is not False or cur.get("handoff") or not cur.get("ownership_ok"):
        reasons.append("維護、交接或管道歸屬尚待核實")
    if (not p.get("publisher_ok") or not p.get("chain_ok") or not p.get("disk_ok")
            or not cur.get("merged") or cur.get("alarm") is not False):
        reasons.append("寄件、磁碟、重放或併帳進度未通過核對")
    healthy = samples[-cfg["healthy_samples"]:]
    if (len(healthy) < cfg["healthy_samples"]
            or len({s.get("checked_at") for s in healthy}) != cfg["healthy_samples"]
            or not all(s.get("healthy") for s in healthy)
            or any(b["at"]-a["at"] > cfg["fresh_s"] for a, b in zip(healthy, healthy[1:]))):
        reasons.append("等候連續健康回報")
    hist = _history(samples, candidate, now, cfg)
    row.update(hist)
    if not hist["history_ok"] or (hist["availability"] or 0) < cfg["control_availability"] or (
            hist["longest_s"] is None or hist["longest_s"] > cfg["max_outage_s"]):
        reasons.append("控制連線歷史不足或中斷超過建議值")
    if not hist["market_ok"] or hist.get("recent_unknown") or hist.get("recent_gaps") != 0:
        reasons.append("指定來源、品種的完整行情未確認或開市期間有缺口")
    _, _, day_at = trading_history(candidate, now, cfg)
    cpu, mem, ledger_size = _costs(samples, candidate, day_at, cfg)
    held = [r for r in active_holds(reservations, now) if r["host"] == host]
    jobs = cur.get("research") or []
    roles = cur.get("roles") or []
    occupied = {(r["pipeline"], r["role"]) for r in roles}
    unstarted = [r for r in held if (r["pipeline"], r["role"]) not in occupied]
    row.update(pipeline_count=len(roles), reserved_mib=sum(r["cost_mib"] for r in held), cost_mib=mem,
               cpu_peak=cpu, volume_costs={}, roles=roles, research_count=len(jobs), handoffs=len(held))
    if len(held) >= cfg["handoffs_per_station"] or (cur.get("light") and (roles or held or jobs)):
        reasons.append("工作站席位或同時交接名額已滿")
    if cur.get("cap") is not None and len(roles) + len(unstarted) >= cur["cap"]:
        reasons.append("已達本站管道上限")
    if row["cpu_p95"] is None or cpu is None:
        reasons.append("缺少整機或同品種週期的處理器尖峰量測")
    else:
        after = cfg["cpu_limit_pct"] - row["cpu_p95"] - cpu - sum(r["cpu_peak"] for r in unstarted)
        row["margins"]["cpu"] = after / cfg["cpu_limit_pct"]
        row["cpu_after_pct"] = cfg["cpu_limit_pct"] - after
        if after < 0:
            reasons.append("加入後處理器用量超過建議上限")
    if not all(number(cur.get(k)) for k in ("total_mib", "budget_mib", "floor_mib", "free_mib")) or (
            cur["budget_mib"] <= 0 or cur["total_mib"] <= 0 or cur["free_mib"] > cur["total_mib"]):
        reasons.append("缺少可靠的即時實體記憶體")
    else:
        static = (cur["budget_mib"] - sum(r["cost_mib"] for r in roles) - sum(j["cost_mib"] for j in jobs)
                  - sum(r["cost_mib"] for r in unstarted) - mem)
        row["margins"]["static_memory"] = static / cur["budget_mib"]
        row["static_after_mib"] = static
        if static < 0:
            reasons.append("靜態記憶體預算不足")
        # Research jobs and side-effectful reservations can be reflected in newer probes.
        # Unstarted reservations stay fully charged even when unrelated programs consume memory.
        reflecting = sorted([*jobs, *[r for r in unstarted if r["state"] == "unconfirmed"]],
                            key=lambda r: r["reserved_at"])
        awaiting = sum(r["cost_mib"] for r in unstarted if r["state"] == "reserved")
        charges = [_Reservation(r.get("owner", "shadow"), r["cost_mib"], r["reserved_at"],
                                r["available_bytes"], r["shadow"]) for r in reflecting]
        for resource, limit in (("physical", cur["floor_mib"]), ("commit", cur.get("commit_floor_mib", 0))):
            available = cur.get("free_mib" if resource == "physical" else "commit_mib")
            if not number(available):
                if resource == "commit" and limit > 0:
                    reasons.append("無法核對可提交記憶體")
                continue
            pending = _pending_bytes(charges, cur.get("checked_at"), resource, int(available*MIB),
                                     shadow_count=len(roles), shadow_cost_mib=candidate["unit_mib"]) / MIB
            after = available - pending - awaiting - mem
            row[resource + "_after_mib"] = after
            margin = (after - limit) / cur["total_mib"]
            row["margins"]["live_memory"] = min(row["margins"].get("live_memory", 1), margin)
            if after < limit:
                reasons.append("加入後實體記憶體低於底線" if resource == "physical" else "加入後可提交記憶體低於底線")
    growth = _growth(samples, day_at, cfg["sample_s"])
    roles_seen = []
    for v in p.get("volumes", []):
        vid = v.get("id")
        vr = v.get("roles") or []
        roles_seen.extend(vr)
        total, free = v.get("total_mib"), v.get("free_mib")
        rate, measured_days = growth.get(vid, (None, 0))
        if not (number(total, 1) and number(free, 0, total) and number(rate)
                and measured_days >= cfg["profile_open_days"] and ledger_size > 0):
            reasons.append("磁碟容量、每小時增量或同型帳本大小尚待量測")
            continue
        # A new seed needs a ZIP (with header margin), extracted ledger and SQLite working copy.
        # Existing master data and retained ledgers are in the measured free space already.
        stage = ((3 * ledger_size + 1) if "ledger" in vr else 0) + (
            candidate.get("missing_master_mib", 0) if "master" in vr else 0)
        booked = sum(r["volume_costs"].get(vid, 0) for r in unstarted if r["state"] == "reserved")
        staging = [_Reservation("shadow", r["volume_costs"].get(vid, 0), r["reserved_at"],
                                {"disk": r.get("volume_available_bytes", {}).get(vid)})
                   for r in sorted(unstarted, key=lambda r: r.get("reserved_at", 0)) if r["state"] == "unconfirmed"]
        booked += _pending_bytes(staging, cur.get("checked_at"), "disk", int(free*MIB)) / MIB
        floor = max(cfg["disk_reserve_mib"], cfg["disk_reserve_fraction"] * total)
        after = free - booked - stage - rate * cfg["offline_hours"] - floor
        row["volume_costs"][vid] = stage
        row["volumes"].append({"id": vid, "roles": vr, "free_mib": free, "total_mib": total, "stage_mib": stage,
                               "booked_mib": booked, "offline_mib": rate * cfg["offline_hours"],
                               "floor_mib": floor, "after_mib": after,
                               "hours": (max(0, free - floor - booked - stage) / rate if rate else None)})
        row["margins"]["disk"] = min(row["margins"].get("disk", 1), after / total)
        if after < 0:
            reasons.append("磁碟預留不足以涵蓋交接與斷網期間")
    if sorted(roles_seen) != ["ledger", "live", "master", "outbox"]:
        reasons.append("未能核對所有實際磁碟區")
    row["additional"] = None
    if not reasons:
        slots = [int(row["static_after_mib"] // mem), int((row["physical_after_mib"] - cur["floor_mib"]) // mem)]
        if cpu:
            slots.append(int((cfg["cpu_limit_pct"]-row["cpu_after_pct"]) // cpu))
        if row.get("commit_after_mib") is not None:
            slots.append(int((row["commit_after_mib"] - cur.get("commit_floor_mib", 0)) // mem))
        slots += [int(v["after_mib"] // v["stage_mib"]) for v in row["volumes"] if v["stage_mib"] > 0]
        if cur.get("cap") is not None:
            slots.append(cur["cap"] - len(roles) - len(unstarted) - 1)
        row["additional"] = 1 if cur.get("light") else 1 + max(0, min(slots))
    row["reasons"] = list(dict.fromkeys(reasons))
    row["minimum_margin"] = min(row["margins"].values()) if len(row["margins"]) == 4 else None
    return row


def preview(context, histories, reservations, now, cfg):
    active = active_holds(reservations, now)
    caps = context["cap"]
    unavailable = sum(1 for name in context["hosts"] if (
        histories.get(name) and histories[name][-1].get("enabled") and (
            not histories[name][-1].get("linked") or not fresh(histories[name][-1].get("checked_at"), now, cfg))))
    rows = []
    for c in context["candidates"]:
        stations = []
        if c.get("session") and c.get("source") and c.get("symbol"):
            for host in sorted(context["hosts"]):
                stations.append(evaluate_station(host, histories.get(host, []), c, active, now, cfg, unavailable >= 2))
        reasons = list(c.get("reasons") or ())
        if not c.get("current") and context["pipelines"] + len(
                {r["pipeline"] for r in active if not r.get("current")}) >= caps:
            reasons.append("已達正式影子總數上限")
        available = sorted((s for s in stations if not s["reasons"] and s["minimum_margin"] is not None),
                           key=lambda s: (s["gap_minutes"], s["longest_s"], -s["minimum_margin"],
                                          s["pipeline_count"], s["host"]))
        if c.get("current"):
            chosen = c["current"]
            if any(s["host"] == chosen and s.get("overload") for s in stations):
                reasons.append(f"原站處理器負載已持續 {cfg['overload_minutes']} 分鐘偏高，建議人工核對搬遷條件")
        elif reasons or not c["eligible"] or not available:
            chosen = None
        else:
            chosen = available[0]["host"]
        rows.append({**{k: c.get(k) for k in ("pipeline", "strategy", "version", "symbol", "timeframe", "source",
                        "current", "compute", "parallel", "eligible", "second_round", *SHA_KEYS)},
                     "recommended": chosen, "reasons": reasons, "stations": stations,
                     "ranked": [s["host"] for s in available], "next_check": now + cfg["sample_s"]})
    return rows
