"""讀同一帳戶、版本及截點的已回傳證據。統計下界只接受原次審計內的雙下界。"""
from __future__ import annotations

from datetime import timedelta
import math
import re
from types import SimpleNamespace

from ..edge.package import STRATEGY_RE
from ..screen.core import read_record
from ..screen.v2_holdout_status import configured_paths, second_round_verdict
from ..screen.v2_second_round import _add_months, _first_round_floor, _reconcile_snapshot
from ..shadow.journal import Journal
from ..shadow.readonly import read_committed, utc_stamp
from ..stratgen.freeze import freeze_status, read_freeze
from ..web.live_mounts import judge
from .preview_draft import _events, _read, digest
from .preview_metrics import number, positive, shadow_equity


def check(key, label, value, threshold, source, ok, detail=None):
    return {"key": key, "label": label, "value": value, "threshold": threshold, "source": source,
            "passed": bool(ok), "detail": detail}


def _terminal_event(path, reservation_id):
    """An identical delivery may repeat. Later evidence cannot repair an earlier receipt."""
    terminal = None
    for row in _events(path):
        if row.get("reservation_id") != reservation_id or row.get("event") not in ("complete", "failed_closed"):
            continue
        if terminal is not None and digest(terminal) != digest(row):
            raise ValueError("同一第二輪收據有互相衝突的終局紀錄")
        terminal = row
    return terminal


def audited_holdout(code, version, settings, first, cutoff, policy):
    verdict = second_round_verdict(code, version, settings=settings)
    base = {"verdict": verdict, "lower": None, "mean": None, "audit_sha256": None}
    if not verdict["passed"]:
        return base
    _, path = configured_paths(settings)
    event = _terminal_event(path, verdict["reservation_id"])
    if (not isinstance(event, dict) or event.get("event") != "complete"
            or (event.get("family_id"), event.get("symbol"), event.get("version_id"), event.get("rules_hash")) !=
            ((first.get("lineage") or {}).get("family_id"), first.get("symbol"), f"{code}:v{version}", first.get("rules_hash"))
            or event.get("reservation_id") != verdict["reservation_id"]
            or utc_stamp(event["completed_at"]) > cutoff):
        raise ValueError("第二輪完成回執與首輪家族、版本、規則或截點不符")
    h = event["holdout"]
    if (h.get("passed") is not True or h.get("n_trades") != verdict["n_trades"]
            or h.get("expectancy_pips") != verdict["expectancy_pips"]):
        raise ValueError("第二輪帳本與審計在讀取期間改動")
    base.update(audit_sha256=digest(event), mean=positive(h["expectancy_pips"], "第二輪均值"),
                completed_at=event["completed_at"])
    boot = h.get("bootstrap") or {}
    if (boot.get("confidence") == policy["second_round_confidence"]
            and boot.get("replicates") == policy["bootstrap_replicates"] and boot.get("seed") == policy["bootstrap_seed"]
            and type(boot.get("n_trades")) is int and boot["n_trades"] == h["n_trades"] > 0
            and type(boot.get("block_length")) is int
            and min(5, h["n_trades"]) <= boot["block_length"] <= h["n_trades"]
            and boot.get("order") == "close_time_then_entry_time_then_stable_trade_id"
            and boot.get("block_sampling") == "circular_contiguous_close_order_blocks_truncated_at_n"
            and boot.get("interval") == "entry_inclusive_exit_exclusive"
            and re.fullmatch("[0-9a-f]{64}", str(boot.get("sample_sha256", "")))):
        try:
            iid = number(boot.get("iid_lower_bound"), "獨立抽樣下界")
            block = number(boot.get("moving_block_lower_bound"), "區塊抽樣下界")
            lower = number(boot.get("lower_bound"), "較嚴下界")
        except ValueError:
            return base
        if lower == min(iid, block):
            base.update(lower=min(iid, block), sample_sha256=boot["sample_sha256"])
    return base


def inspect_shadow(shadow, pipe, cutoff, closures):
    def full_snapshot(db, config, status):
        strategy, = db.execute("SELECT strategy FROM pipeline WHERE id=1").fetchone()
        return {"config": config, "status": status, "strategy_bytes": strategy,
                "market": Journal._market(db), "skips": Journal._skips(db, -1), **Journal._ledgers(db, -1)}

    snap = read_committed(shadow, pipe, full_snapshot)
    cfg = snap["config"]
    if cfg.get("id") != pipe or not STRATEGY_RE.fullmatch(str(cfg.get("strategy", ""))):
        raise ValueError("管道策略代號不符")
    out = {"cfg": cfg, "as_of": snap["status"].get("as_of"), "daily": {}, "metrics": {}, "reconciled": False}
    if cfg.get("simulated") is not False or pipe.startswith("drill-") or cfg.get("engine", "native") != "native":
        out["error"] = "僅限實際加入的原生引擎影子"
        return out
    exceptions = closures.get((cfg.get("source"), cfg.get("symbol")), ())
    try:
        metrics = shadow_equity(snap, cutoff, closures=exceptions)
        out.update(metrics={k: metrics[k] for k in ("drawdown_pct", "closed", "net_usd")}, daily=metrics["daily"])
        # 策略位元組、行情和完整交易均取自同一次唯讀 SQLite 快照，重放不接觸外部行情。
        journal = SimpleNamespace(strategy_bytes=lambda: snap["strategy_bytes"])
        rec = _reconcile_snapshot(journal, snap, exceptions)
        required = {"trades", "orders", "rejects", "state", "skips"}
        ok = (rec["passed"] is True and set(rec["checks"]) == required
              and all(v is True for v in rec["checks"].values()))
        out.update(reconciled=ok, snapshot_sha256=rec.get("snapshot_sha256"))
    except Exception as exc:
        out["error"] = f"影子行情、成本或對帳證據不完整（{exc}）"
    return out


def candidate_checks(sh, root, settings, policy, shadow_rules, tradable, cutoff):
    cfg, metrics = sh["cfg"], sh["metrics"]
    pipe, code, version = cfg["id"], cfg["strategy"], cfg["version"]
    code_dir = root / "strategies" / code
    fz = freeze_status(code_dir)
    first = read_record(code_dir) or {}
    frozen = (read_freeze(code_dir) or {}).get("current") or {}
    native = (cfg.get("simulated") is False and cfg.get("engine", "native") == "native"
              and not pipe.startswith("drill-") and cfg.get("spec", {}).get("quote_currency") == "USD")
    first_ok = (fz.get("version") == version and first.get("ruleset_id") == "two_round_v2"
                and first.get("passed") is True and first.get("first_round_passed") is True
                and all(first.get(k) == cfg.get(k) for k in ("version", "symbol", "timeframe", "sheet_sha256", "code_sha256"))
                and bool(first.get("rules_hash")) and bool((first.get("lineage") or {}).get("family_id"))
                and fz.get("sheet_sha256") == cfg.get("sheet_sha256") and fz.get("code_sha256") == cfg.get("code_sha256")
                and cfg.get("deps_sha256") == (frozen.get("deps") or {}).get("combined") and bool(cfg.get("deps_sha256")))
    r2_error = None
    try:
        r2 = audited_holdout(code, version, settings, first, cutoff, policy)
    except (KeyError, OSError, ValueError, TypeError) as exc:
        r2_error = str(exc)
        r2 = {"verdict": {"passed": False, "detail": "第二輪完成回執不符"}, "lower": None, "mean": None}
    start = utc_stamp(cfg["start"])
    end = utc_stamp(sh["as_of"]) if sh.get("as_of") else None
    days = (cutoff - start).days if start <= cutoff else None
    complete = metrics.get("closed")
    floor = mean = None
    try:
        floor = _first_round_floor(first)
        spec = first["round1"]["symbol_spec"]
        same_unit = all(spec[k] == cfg["spec"][k] for k in ("pip_size", "contract_size", "quote_currency"))
        denom = (positive(spec["pip_size"], "點值") * positive(spec["contract_size"], "合約")
                 * positive(first["round1"]["expectancy_lots"], "首輪基準手數"))
        if same_unit and complete and first_ok:
            mean = number(metrics["net_usd"], "已平倉淨額") / denom / complete
    except (KeyError, ValueError, TypeError, RuntimeError):
        pass
    old_months, old_n = shadow_rules["minimum_calendar_months"], shadow_rules["minimum_closed_trades"]
    old_ok = bool(first_ok and sh["reconciled"] and mean is not None and floor is not None and mean >= floor
                  and complete >= old_n and end >= _add_months(start, old_months)
                  and utc_stamp(first["screened_at"]) <= start)
    mount = judge({"code": code, "symbol": cfg.get("symbol"), "freeze": fz,
                   "lifecycle": "passed" if first_ok else "pending"}, [cfg], tradable,
                  holdout_fn=lambda *_: r2["verdict"], shadow_fn=lambda *_: {"passed": old_ok, "detail":
                      f"滿 {old_months} 個月及 {old_n} 筆、期望值及對帳證據" if old_ok else "既有影子資格證據未齊"})
    sources = {"frozen": "凍結記錄、規則單與程式指紋", "screen": "當版兩輪制首輪及去重記錄",
               "holdout": "家族帳本與第二輪完成回執", "shadow": "實時影子完整帳本與重放對帳",
               "symbol": "真倉可交易品種表"}
    checks = [check(m["key"], m["label"], m["detail"], "符合掛載資格", sources[m["key"]], m["ok"])
              for m in mount["checks"]]
    l2, e2 = r2.get("lower"), r2.get("mean")
    minimum = max(floor, l2, policy["second_mean_fraction"] * e2) if None not in (floor, l2, e2) else None
    lineage = bool(r2.get("completed_at") and utc_stamp(r2["completed_at"]) <= start)
    sha = sh.get("snapshot_sha256") if sh.get("reconciled") else None
    d = metrics.get("drawdown_pct")
    checks += [
        check("native", "原生美元合約實時影子", cfg.get("symbol"), "美元直接計價、非演練", "管道登記與合約規格", native),
        check("lineage", "第二輪通過後實際加入", cfg.get("start"), r2.get("completed_at"), "第二輪完成回執與影子登記", lineage),
        check("reconciliation", "影子帳逐項相符", sha, "交易、委託、拒單、帳戶與行情齊備", "影子快照對帳", bool(sha), sh.get("error")),
        check("shadow_days", "實際加入日數", days, f"≥ {policy['shadow_days']} 日", "影子登記與最後已收行情",
              days is not None and days >= policy["shadow_days"]),
        check("closed", "完整平倉筆數", complete, f"≥ {policy['closed_trades']} 筆", "加入後完整交易，不拆算部分平倉",
              complete is not None and complete >= policy["closed_trades"]),
        check("first_floor", "首輪淨期望下界", floor, "> 0 點／筆", "同版首輪兩法較低下界", first_ok and floor is not None and floor > 0),
        check("second_mean", "第二輪每筆淨期望", e2, "> 0 點／筆", "同一家族、版本及收據的完成回執",
              e2 is not None and e2 > 0, r2_error),
        check("second_floor", "第二輪淨期望下界", l2, f"兩法 {100*policy['second_round_confidence']:g}% 較低值 > 0 點／筆",
              "原次第二輪抽樣證據", l2 is not None and l2 > 0, r2_error),
        check("expectancy", "影子每筆淨期望", mean, f"≥ {minimum:g} 點／筆" if minimum is not None else
              "取首輪下界、第二輪下界、第二輪均值乘數三者最大值", "完整已平倉淨額與首輪基準手數",
              bool(sha) and mean is not None and minimum is not None and mean >= minimum),
        check("drawdown", "逐根含浮動最大回撤", d, f"≤ {policy['max_drawdown_pct']:g}%", "影子逐根買賣價、成本及完整持倉",
              bool(sha) and d is not None and d <= policy["max_drawdown_pct"], sh.get("error"))]
    evidence = {"family": (first.get("lineage") or {}).get("family_id"), "reservation_id": r2["verdict"].get("reservation_id"),
                "audit_sha256": r2.get("audit_sha256"), "sample_sha256": r2.get("sample_sha256"),
                "shadow_sha256": sha, "as_of": sh["as_of"], "program_sha256": cfg.get("code_sha256"),
                "engine_sha256": cfg.get("deps_sha256")}
    return checks, evidence


def _account_tickets(path, summary, cutoff):
    """核對逐帳號回傳帳與券商摘要。紙上事件不產生實票，部分平倉跟隨剩餘票號。"""
    login, server, ws = summary["login"], summary["server"], summary["workstation"]
    pending, commands, legs, ids = set(), {}, {}, {}
    anchored = False
    for ev in _events(path):
        if ev.get("login") != login:
            continue
        if (ev.get("workstation") != ws or type(ev.get("seq")) is not int or ev["seq"] > summary["seq"]
                or utc_stamp(ev["received_at"]) > cutoff):
            raise ValueError("事件與帳戶摘要不在同一截點")
        eid = ev.get("id")
        if type(eid) is not int or eid <= 0:
            raise ValueError("帳戶事件缺少識別碼")
        stamp = digest({k: v for k, v in ev.items() if k not in ("received_at", "seq")})
        if eid in ids:
            if ids[eid] == stamp:
                continue
            raise ValueError("帳戶事件序號的內容不一致")
        ids[eid] = stamp
        kind, data, cid, sid = ev["kind"], ev["data"], ev.get("cid"), ev.get("strategy")
        if data.get("truncated"):
            raise ValueError("帳戶事件內容未完整回傳")
        if kind == "gateway_start":
            acc = data.get("account") or {}
            if (acc.get("server"), acc.get("login")) != (server, login):
                raise ValueError("事件帳本含其他伺服器或帳號")
            anchored = True
        if kind == "account_switch" and (data.get("to"), data.get("server"), data.get("trade_mode")) != (login, server, "real"):
            raise ValueError("事件帳本含其他伺服器或非真倉身分")
        if kind == "command":
            if not anchored or not cid or cid in commands:
                raise ValueError("指令來源或識別碼無法核對")
            commands[cid] = (sid, data)
            pending.add(cid)
        elif kind in ("lost", "cancel", "result"):
            if cid not in commands or commands[cid][0] != sid:
                raise ValueError("指令事件找不到同策略的原始委託")
            pending.discard(cid)
            if kind != "result" or data["result"]["status"] != "done":
                continue
            result, command = data["result"], commands[cid][1]
            key, action = (sid, command["leg_id"]), command["action"]
            if action in ("open", "pending"):
                legs[key] = (result["ticket"], positive(result.get("lots") or command["lots"], "實票手數"))
            elif action == "delete":
                legs.pop(key, None)
            elif action == "close":
                ticket, lots = legs[key]
                left = round(lots - positive(result.get("lots") or command["lots"], "減倉手數"), 8)
                if left > 0:
                    legs[key] = (result.get("rest_ticket") or ticket, left)
                else:
                    del legs[key]
        elif kind == "leg_map":
            leg = data["leg"]
            legs[sid, data["leg_id"]] = (leg["ticket"], positive(leg["lots"], "實票手數"))
        elif kind == "leg_update":
            key, fields = (sid, data["leg_id"]), data["fields"]
            ticket, lots = legs[key]
            legs[key] = (fields.get("ticket", ticket), positive(fields.get("lots", lots), "實票手數"))
        elif kind == "leg_gone":
            ticket, _ = legs.pop((sid, data["leg_id"]))
            if data["ticket"] != ticket:
                raise ValueError("退場票號與帳本不符")
    if not anchored or pending:
        raise ValueError("帳戶事件缺失或指令尚待確認")
    owned = {(sid, ticket): lots for (sid, _), (ticket, lots) in legs.items()}
    actual = {(p["strategy"], p["ticket"]): positive(p["lots"], "券商實票手數") for p in summary["positions"]}
    if (len(owned) != len(legs) or len(actual) != len(summary["positions"]) or actual.keys() != owned.keys()
            or any(not math.isclose(owned[k], actual[k], abs_tol=1e-9) for k in owned)):
        raise ValueError("帳戶實票、策略與在場手數無法對齊")


def account_members(edge, account, base, state, cutoff, max_age):
    """同帳號所有執行策略、正在切換、退役或紙上仍有實票的條目。未明在途指令阻擋試算。"""
    ws, server, login = (account[k] for k in ("workstation", "server", "login"))
    gateway = edge / ws / "gateway"
    summary = _read(gateway / "accounts" / f"{login}.json")
    latest = _read(gateway / "latest.json")
    if (summary.get("workstation"), summary.get("server"), summary.get("login"), summary.get("trade_mode")) != (
            ws, server, login, "real") or latest != summary or summary.get("current") is not True:
        raise ValueError("帳號、伺服器或當下登入摘要不符")
    if not timedelta(0) <= cutoff - utc_stamp(summary["at"]) <= timedelta(seconds=max_age):
        raise ValueError("帳戶摘要已過期")
    # The station keeps publishing summaries even after broker contact stops.
    ea = summary.get("ea")
    if (summary.get("send_state") not in ("sending", "real_unarmed", "disabled", "dry")
            or not isinstance(ea, dict) or not ea.get("last_book_at")
            or not timedelta(0) <= cutoff - utc_stamp(ea["last_book_at"]) <= timedelta(seconds=max_age)
            or utc_stamp(ea["last_book_at"]) > utc_stamp(summary["at"])):
        raise ValueError("券商快照缺失、已過期或時間不符")
    if summary.get("currency") != "USD" or type(summary.get("foreign_tickets")) is not int or summary["foreign_tickets"] != 0:
        raise ValueError("美元結算或外來票據風險未核清")
    if type(summary["commands"].get("active")) is not int or summary["commands"]["active"] != 0:
        raise ValueError("有在途或未核實的指令")
    if not isinstance(summary["positions"], list) or not isinstance(summary["strategies"], dict):
        raise ValueError("帳戶部位或策略清單缺失")
    _account_tickets(gateway / "events.jsonl", summary, cutoff)
    all_entries = {e["strategy_id"]: e for e in base["entries"] + base["retiring"]}
    if len(all_entries) != len(base["entries"]) + len(base["retiring"]):
        raise ValueError("同一策略版本同時對應多條路由，無法核實實票")
    positions = {p["strategy"] for p in summary["positions"]}
    routes = summary["strategies"]
    if positions - all_entries.keys() or routes.keys() - all_entries.keys():
        raise ValueError("實票或帳戶路由與生效包不符")
    members = set(positions)
    for sid, entry in all_entries.items():
        mode, binding = entry.get("mode"), entry.get("account_binding")
        applicable = not binding or (binding["server"] == server and login in binding["logins"])
        row = routes.get(sid)
        if row and (row.get("pipeline") != entry["pipeline"] or row.get("magic") != entry["magic"]):
            raise ValueError("帳戶策略的管道或下單編號不符")
        if mode == "exec" and applicable:
            if not row or row.get("mode") != "exec":
                raise ValueError("執行條目欠缺同帳號路由回報")
            members.add(sid)
        if row and (row.get("transition") or row.get("live_tickets")):
            members.add(sid)
        if mode == "paper" and row and row.get("mode") != "paper":
            raise ValueError("帳戶模式與生效包不符")
    return {sid: all_entries[sid]["pipeline"] for sid in sorted(members)}, summary
