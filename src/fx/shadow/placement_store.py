"""Local measurements and reservation ledger. Reading the console never creates a directory or probes a host."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from ..edge.shadow_retirement import OP_ID
from . import placement as plan


def _path(runs):
    return Path(runs) / "_shadow_placement" / "measurements.sqlite3"


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _write(runs):
    p = _path(runs)
    p.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(p, timeout=5)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS samples(host TEXT, at INTEGER, body TEXT NOT NULL, PRIMARY KEY(host, at));
        CREATE TABLE IF NOT EXISTS current(id INTEGER PRIMARY KEY CHECK(id = 1), body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS observed(host TEXT PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS reservations(id TEXT PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY CHECK(id = 1), body TEXT NOT NULL);
    """)
    return db


def _reconcile(db, context):
    # Observe a manual operation only through its durable Mac intent. Missing status
    # or a lost station reply must never free space by the clock.
    operations = {(row["pipeline"], row["host"]): row for row in context.get("operations", [])}
    for rid, raw in db.execute("SELECT id,body FROM reservations").fetchall():
        r = json.loads(raw)
        op = operations.get((r["pipeline"], r["host"]))
        if (r["state"] not in ("reserved", "unconfirmed") or not op
                or op["kind"] != "seed" or op.get("phase") != r["role"]
                or (r.get("handoff_id") and r["handoff_id"] != op["id"])
                or (placement_at := plan.epoch(op["started_at"])) is None
                or placement_at + 1 < r["reserved_at"] or placement_at >= r["expires_at"]):
            continue
        state = {"seeded": "resident", "aborted": "released"}.get(op["step"], "unconfirmed")
        db.execute("UPDATE reservations SET body=? WHERE id=?", (_dump({
            **r, "state": state, "step": op["step"], "handoff_id": op["id"]}), rid))


def record(runs, context, samples, now, cfg):
    with closing(_write(runs)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for s in samples:
            prior = db.execute("SELECT body FROM samples WHERE host=? ORDER BY at DESC LIMIT 1", (s["host"],)).fetchone()
            s = dict(s)
            s["cpu_pct"] = None
            if prior:
                prev = json.loads(prior[0])
                if s["at"] - prev["at"] < cfg["sample_s"]:
                    continue
                tick = (s.get("placement") or {}).get("ticks")
                old = (prev.get("placement") or {}).get("ticks")
                if (s.get("checked_at") != prev.get("checked_at") and tick and old and tick[1] > old[1]
                        and 0 <= tick[0] - old[0] <= tick[1] - old[1]
                        and s["at"] - prev["at"] <= cfg["fresh_s"]):
                    s["cpu_pct"] = 100 * (tick[0] - old[0]) / (tick[1] - old[1])
            raw = _dump(s)
            db.execute("INSERT INTO samples VALUES(?,?,?)", (s["host"], s["at"], raw))
            if s.get("free_mib") is not None and plan.fresh(s.get("checked_at"), now, cfg):
                db.execute("INSERT OR REPLACE INTO observed VALUES(?,?)", (s["host"], raw))
        db.execute("DELETE FROM samples WHERE at<?", (now - 86400 * (3 * cfg["history_open_days"] + 10),))
        context = {**context, "readings_revision": plan.revision(samples)}
        _reconcile(db, context)
        db.execute("INSERT OR REPLACE INTO current VALUES(1,?)", (_dump({**context, "at": now}),))
    _publish(runs, now, cfg)


def _inputs(db, cfg):
    found = db.execute("SELECT body FROM current WHERE id=1").fetchone()
    if not found:
        return None
    context = json.loads(found[0])
    histories = {h: [] for h in context["hosts"]}
    windows = [plan.trading_history(c, context["at"], cfg)[1] for c in context["candidates"]
               if c.get("session") and c.get("source") and c.get("symbol")]
    earliest = min((int(w[0]) for w in windows if len(w)), default=context["at"])
    earliest -= max(cfg["cpu_window_min"], cfg["overload_minutes"]) * 60
    for h, raw in db.execute("SELECT host,body FROM observed"):
        last = json.loads(raw)
        if h in histories and last["at"] < earliest:
            histories[h].append(last)
    for h, payload in db.execute("SELECT host, body FROM samples WHERE at>=? ORDER BY host,at", (earliest,)):
        if h in histories:
            histories[h].append(json.loads(payload))
    reservations = [json.loads(row[0]) for row in db.execute("SELECT body FROM reservations ORDER BY id")]
    # A refresh with new evidence, outstanding reservations or a policy change invalidates the preview.
    version = plan.revision([context, cfg, reservations])
    return context, histories, reservations, version


def _empty(cfg, message):
    return {"suggested_values": cfg["status"], "preview_only": True, "budget_revision": cfg["revision"],
            "stations": [], "pipelines": [], "message": message, "at": None}


def _result(inputs, now, cfg):
    if inputs is None:
        return _empty(cfg, "等候研究派工回報工作站負載")
    ctx, hist, held, version = inputs
    rows = plan.preview(ctx, hist, held, now, cfg)
    active = plan.active_holds(held, now)
    stations = []
    for host in sorted(ctx["hosts"]):
        samples = hist[host]
        cur = samples[-1] if samples else {}
        # Keep the last real reading (and its original time) visible through an outage.
        observed = next((s for s in reversed(samples) if s.get("free_mib") is not None and s.get("checked_at")), {})
        e = observed.get("placement") or {}
        candidates = [s for r in rows for s in r["stations"] if s["host"] == host]
        stations.append({"host": host, "checked_at": cur.get("checked_at"), "measured_at": observed.get("checked_at"),
            "stale": not cur.get("linked") or not plan.fresh(cur.get("checked_at"), now, cfg),
            "total_mib": observed.get("total_mib"), "available_mib": observed.get("free_mib"),
            "cpu_p95": plan._cpu(samples, observed.get("at", now), cfg), "volumes": e.get("volumes", []),
            "roles": cur.get("roles", []), "research": len(cur.get("research", [])),
            "research_slots": cur.get("research_slots"), "last_merge": cur.get("last_merge"),
            "last_contact": cur.get("last_contact"), "quotes": e.get("quotes", []),
            "outage_s": max((s["outage_s"] for s in candidates if s.get("outage_s") is not None), default=None),
            "reserved_mib": sum(r["cost_mib"] for r in active if r["host"] == host),
            "reservations": [{k: r[k] for k in ("pipeline", "role", "state", "cost_mib", "expires_at")}
                             for r in active if r["host"] == host]})
    return {"suggested_values": cfg["status"], "budget_revision": cfg["revision"], "at": ctx["at"],
            "version": version, "preview_only": True, "stations": stations, "pipelines": rows,
            "operations": ctx.get("operations", []),
            "message": "量測已過期，等候下一次更新" if not plan.fresh(ctx["at"], now, cfg) else None}


def _publish(runs, now, cfg):
    # Build the large historical window on the producer. The console reads a small report.
    with closing(_write(runs)) as db:
        db.execute("BEGIN")
        inputs = _inputs(db, cfg)
        db.commit()
        report = _result(inputs, now, cfg)
        report["settings_sha256"] = plan.revision(cfg)
        db.execute("BEGIN IMMEDIATE")
        ctx = json.loads(db.execute("SELECT body FROM current WHERE id=1").fetchone()[0])
        held = [json.loads(v) for (v,) in db.execute("SELECT body FROM reservations ORDER BY id")]
        if plan.revision([ctx, cfg, held]) == inputs[-1]:
            db.execute("INSERT OR REPLACE INTO reports VALUES(1,?)", (_dump(report),))
        db.commit()


def view(runs, now=None, cfg=None):
    cfg = plan.policy() if cfg is None else cfg
    p = _path(runs)
    waiting = "等候研究派工回報工作站負載"
    if not p.is_file():
        return _empty(cfg, waiting)
    try:
        with closing(sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT body FROM reports WHERE id=1").fetchone()
        if not row:
            return _empty(cfg, waiting)
        report = json.loads(row[0])
        now = time.time() if now is None else now
        obsolete = report.pop("settings_sha256") != plan.revision(cfg) or not plan.fresh(report["at"], now, cfg)
        if obsolete:
            report["message"] = "量測已過期或預算已變更，等候下一次更新"
            report["version"] = None
        for station in report["stations"]:
            station["stale"] |= obsolete or not plan.fresh(station["measured_at"], now, cfg)
        for decision in report["pipelines"]:
            stale = set()
            for station in decision["stations"]:
                until = station.get("valid_until")
                if obsolete or until is None or until < now:
                    station["reasons"] = list(dict.fromkeys([*station["reasons"], "量測已過期，等候新回報"]))
                    stale.add(station["host"])
            decision["ranked"] = [s for s in decision["ranked"] if s not in stale]
            if not decision["current"] and decision["recommended"] in stale:
                decision["recommended"] = next(iter(decision["ranked"]), None)
                if not decision["recommended"]:
                    decision["reasons"].append("等候工作站的最新量測")
        return report
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, OverflowError):
        return _empty(cfg, "工作站量測資料尚待核對")

def reserve(runs, operation, pipeline, host, expected, operator, *, now=None, cfg=None):
    """Internal local reservation only. No CLI, HTTP route or remote transport can be reached from here."""
    cfg = plan.policy() if cfg is None else cfg
    if cfg["execution_enabled"] is not True:
        raise PermissionError("影子資源分派目前僅供預覽")
    if not isinstance(operation, str) or not OP_ID.fullmatch(operation) or not isinstance(operator, str) or not operator:
        raise ValueError("請提供交接編號與操作者")
    now = time.time() if now is None else now
    with closing(_write(runs)) as db:
        # Compute outside the write lock; recheck the exact context and reservation revision on commit.
        db.execute("BEGIN")
        previous = db.execute("SELECT body FROM reservations WHERE id=?", (operation,)).fetchone()
        if previous:
            row = json.loads(previous[0])
            if (row["pipeline"], row["host"], row["expected"], row["operator"]) != (pipeline, host, expected, operator):
                raise ValueError("交接編號已供其他請求使用")
            if row["state"] == "reserved" and now >= row["expires_at"]:
                return {**row, "state": "expired"}
            return row
        inputs = _inputs(db, cfg)
        db.commit()
        if inputs is None or inputs[-1] != expected or not plan.fresh(inputs[0]["at"], now, cfg):
            raise ValueError("分派預覽已變更或過期")
        ctx, histories, held, _ = inputs
        if any(r["pipeline"] == pipeline for r in plan.active_holds(held, now)):
            raise ValueError("此管道已有預留")
        decision = next((r for r in plan.preview(ctx, histories, held, now, cfg) if r["pipeline"] == pipeline), None)
        if not decision or decision["current"] or decision["recommended"] != host:
            raise ValueError("此管道目前無法預留該工作站")
        s = next(s for s in decision["stations"] if s["host"] == host)
        sample = histories[host][-1]
        row = {"id": operation, "pipeline": pipeline, "current": decision["current"], "host": host, "role": "parallel",
               "state": "reserved", "expected": expected, "operator": operator, "reserved_at": now,
               "expires_at": now + cfg["reservation_ttl_s"], "snapshot": ctx["at"], "step": "reserved",
               "registry_revision": ctx["registry_revision"], "assignments_revision": ctx["assignments_revision"],
               "version": decision["version"], "budget_revision": cfg["revision"],
               "cost_mib": s["cost_mib"], "cpu_peak": s["cpu_peak"], "volume_costs": s["volume_costs"],
               "volume_available_bytes": {v["id"]: int(v["free_mib"]*1024**2) for v in s["volumes"]},
               "shadow": s["pipeline_count"], "available_bytes": {
                   k: int(sample[v]*1024**2) for k, v in (("physical", "free_mib"), ("commit", "commit_mib"))
                   if sample.get(v) is not None}}
        db.execute("BEGIN IMMEDIATE")
        current = json.loads(db.execute("SELECT body FROM current WHERE id=1").fetchone()[0])
        bookings = [json.loads(v) for (v,) in db.execute("SELECT body FROM reservations ORDER BY id")]
        if plan.revision([current, cfg, bookings]) != expected:
            duplicate = next((r for r in bookings if r["id"] == operation), None)
            if duplicate == row or (duplicate and all(duplicate[k] == row[k] for k in ("pipeline", "host", "expected", "operator"))):
                return duplicate
            raise ValueError("分派預覽已變更，請重新查看")
        db.execute("INSERT INTO reservations VALUES(?,?)", (operation, _dump(row)))
        db.commit()
    _publish(runs, now, cfg)
    return row
