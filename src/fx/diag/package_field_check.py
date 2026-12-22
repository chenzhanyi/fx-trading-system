"""用 Mac 寄件匣內的生效事件、影子增量、原始目標單及退役回執核對 E3 交接。"""
from __future__ import annotations

import json
from collections import defaultdict

from ..edge import shadow_protocol as sp
from ..edge.outbox import decode_body, parse_iso
from ..edge.package import is_drill, validate_entry_state
from ..live.target_book import _Unmappable, _apply_native, decode_book
from .edge_evidence import EvidenceError, cursor_at, records

CHANGES = {"added": "新增條目不接管舊倉", "removed": "退役條目管到出場"}


def _key(as_of, state):
    return parse_iso(as_of), state["n_decisions"], state["n_closed"], state["balance"], state["equity"]


def _returned(directory, end, pipeline):
    """目標可能先於同輪生效事件入寄件匣；以工作站記錄的時刻劃分，不依到達順序。"""
    events, books = defaultdict(list), defaultdict(dict)
    seen = set()
    first_seq = None
    for rec in records(directory, end):
        if first_seq is None:
            first_seq = rec["seq"]
        if rec["kind"] == "package_event":
            raw = decode_body(rec)
            event = json.loads(raw)
            pipe, kind = event.get("pipeline"), event.get("event")
            if kind not in {"entry_effective", "retired_done"} or not pipe or is_drill(pipe):
                continue
            if pipeline and pipe != pipeline:
                continue
            if event.get("workstation") != directory.name or str(event.get("version")) != rec["path"]:
                raise EvidenceError(f"第 {rec['seq']} 筆事件的工作站或版本不符")
            if raw not in seen:
                seen.add(raw)
                events[pipe].append({**event, "outbox_seq": rec["seq"]})
        elif rec["kind"] == "target_book" and (not pipeline or rec["path"] == pipeline) and not is_drill(rec["path"]):
            book = decode_book(decode_body(rec).decode("utf-8"))
            if book["pipeline"] != rec["path"]:
                raise EvidenceError(f"第 {rec['seq']} 筆目標單的管道不符")
            if book["engine"] != "native":
                continue
            pipe_books = books[rec["path"]]
            index = book["seq"]
            if index in pipe_books:
                if pipe_books[index] != book:
                    raise EvidenceError(f"{rec['path']} 的目標單 {index} 重號且內容不同")
            else:
                if pipe_books and index != next(reversed(pipe_books)) + 1:
                    raise EvidenceError(f"{rec['path']} 的目標單序號不連續")
                pipe_books[index] = book
    return events, books, first_seq


def _shadow(directory, end, books):
    """保留目標快照及其間的持倉變化。成交原文取自最終分片。"""
    needed = {pipe: {_key(b["shadow"]["as_of"], b["shadow"]) for b in rows.values() if b["shadow"]["as_of"]}
              for pipe, rows in books.items()}
    snaps, exits, interim = {}, defaultdict(list), defaultdict(list)
    for rec in records(directory, end):
        pipe = rec["path"]
        if rec["kind"] not in sp.KINDS or pipe not in needed:
            continue
        body = sp.parse_body(rec["kind"], decode_body(rec))
        if body["pipeline"] != pipe:
            raise EvidenceError(f"第 {rec['seq']} 筆影子快照管道不符")
        if body["status"] is None:
            continue
        status = json.loads(body["status"])
        execution = status.get("execution")
        identity = (body["config_sha256"], body["strategy_sha256"])
        for kind, _, raw in body.get("ledger", []):
            if kind == "trades":
                row = json.loads(raw)
                exits[(pipe, identity, row["trade_id"])].append((rec["seq"], row))
        if not isinstance(execution, dict) or not status.get("as_of"):
            continue
        try:
            key = _key(status["as_of"], execution)
        except (KeyError, TypeError, ValueError):
            continue
        if key not in needed[pipe]:
            pos = execution.get("position")
            if pos:
                # Keep only the fields used by the native position projection.
                ref = (pipe, identity, pos["trade_id"], parse_iso(pos["entry_time"]))
                subset = {k: execution.get(k) for k in ("position", "order", "pending", "n_closed")}
                interim[ref].append((status["as_of"], subset, rec["seq"]))
            continue
        idx = (pipe, key)
        prev = snaps.get(idx)
        point = (identity, execution, rec["seq"])
        if idx not in snaps:
            snaps[idx] = point
        elif prev and prev[:2] != point[:2]:
            snaps[idx] = None  # 同時刻與計數卻是兩種持倉，不能猜哪份產生目標
    return snaps, exits, interim


def _project(book, snap):
    # 沿用原生目標的平倉、減倉、移動止損投影；此核對不呼叫被驗收的包閘門。
    # symbol 是投影的直通欄位。空目標時只需知道原本是否仍持有，無須猜品種。
    legs = book["positions"] + book["pending"]
    symbol = legs[0]["symbol"] if legs else ""
    return _apply_native(snap, symbol, book["risk_basis"], book["as_of_bar"])[0]


def _case(pipe, event, stop_at, done_events, books, snaps, exits, interim):
    detail = event["detail"]
    change = "added" if detail["change"] == "revived" else detail["change"]
    case = {"pipeline": pipe, "version": event["version"], "change": detail["change"],
            "effective_event_seq": event["outbox_seq"], "result": "未驗", "evidence": []}
    state = validate_entry_state(detail["entry_state"])
    since = parse_iso(state["active_since"])
    cut = since if change == "added" else parse_iso(state["retire_at"])
    if state["role"] != ("active" if change == "added" else "retiring") or parse_iso(detail["effective_at"]) != cut:
        raise EvidenceError("生效事件與交接起點或角色不同")
    start = parse_iso(event["at"])
    if start < cut:
        raise EvidenceError("工作站事件早於條目生效")
    # 在退役前已跟著同一份目標持有，才能證明是舊部位一路管到出場。
    prior = next((b for b in reversed(books.values()) if since <= parse_iso(b["recorded_at"]) < start), None)
    unknown = False
    held = {}
    matched = {}
    for seq, book in books.items():
        if not start <= parse_iso(book["recorded_at"]) < stop_at:
            continue
        if change == "removed" and parse_iso(book["as_of_bar"]) < cut:
            continue
        shadow = book["shadow"]
        if book["status"] != "ok" or not shadow["as_of"]:
            unknown = True
            continue
        hit = snaps.get((pipe, _key(shadow["as_of"], shadow)))
        if not hit:
            unknown = True
            continue
        identity, snap, shadow_seq = hit
        if "position" not in snap or "pending" not in snap or "order" not in snap:
            unknown = True
            continue
        try:
            projected = _project(book, snap)
        except (KeyError, TypeError, ValueError, _Unmappable):
            unknown = True
            continue
        pos = snap.get("position")
        matched[seq] = (shadow_seq, identity, book)
        witness = {"target_seq": seq, "shadow_seq": shadow_seq}
        if change == "added":
            if not pos or parse_iso(pos["signal_time"]) >= since:
                continue
            leg_id = f"t{pos['trade_id']}"
            if book["positions"] or book["pending"]:
                return {**case, "result": "未通過", "reason": "影子僅有生效前決策的舊倉，目標仍要求持倉或掛單",
                        "evidence": [witness]}
            crossed_cut = parse_iso(shadow["as_of"]) >= cut or any(
                parse_iso(row["entry_time"]) == parse_iso(pos["entry_time"]) and parse_iso(row["exit_time"]) >= cut
                for _, row in exits[(pipe, identity, pos["trade_id"])])
            if (parse_iso(pos["entry_time"]) < since and crossed_cut
                    and any(leg["leg_id"] == leg_id for leg in projected) and not case["evidence"]):
                case["evidence"].append({**witness, "leg_id": leg_id})
        else:
            eligible = bool(pos and parse_iso(pos["signal_time"]) >= since and parse_iso(pos["entry_time"]) < cut)
            expected = projected if eligible else []
            if book["positions"] != expected or book["pending"]:
                return {**case, "result": "未通過", "reason": "退役目標與舊倉應有的持倉、保護價或掛單不同",
                        "evidence": [witness]}
            if expected and prior and prior["status"] == "ok" and prior["shadow"]["as_of"]:
                leg = expected[0]
                before = snaps.get((pipe, _key(prior["shadow"]["as_of"], prior["shadow"])))
                same = any(p["state"] == "open" and p["leg_id"] == leg["leg_id"]
                           and p["symbol"] == leg["symbol"] and p["side"] == leg["side"]
                           and p["entry_time"] == leg["entry_time"] for p in prior["positions"])
                old_pos = before[1].get("position") if before else None
                if (same and old_pos and before[0] == identity and prior["strategy_id"] == book["strategy_id"]
                        and old_pos.get("trade_id") == pos["trade_id"]
                        and parse_iso(old_pos["entry_time"]) == parse_iso(pos["entry_time"])):
                    key = (identity, pos["trade_id"], pos["entry_time"])
                    if key not in held or parse_iso(shadow["as_of"]) >= parse_iso(held[key]["last_held_at"]):
                        held[key] = {**witness, "leg_id": leg["leg_id"], "prior_target_seq": prior["seq"],
                                     "last_held_at": shadow["as_of"]}
    if change == "added":
        if case["evidence"] and not unknown:
            return {**case, "result": "通過", "reason": "同時刻影子仍持有舊倉，生效後目標未接管"}
        return {**case, "reason": "缺少舊倉仍應持有時的同時刻影子快照或有效目標單"}
    if not held:
        return {**case, "reason": "缺少可核對退役前後仍由同一條目管理的持倉與目標"}
    for done in done_events:
        d = done["detail"]
        if not start <= parse_iso(done["at"]) < stop_at or d.get("entry_state") != state:
            continue
        hit = matched.get(d.get("seq"))
        if not hit or not d.get("as_of_bar"):
            continue
        shadow_seq, identity, book = hit
        if (parse_iso(d["as_of_bar"]) < parse_iso(book["as_of_bar"])
                or parse_iso(done["at"]) < parse_iso(book["recorded_at"])):
            continue
        if book["positions"] or book["pending"]:
            return {**case, "result": "未通過", "reason": "完成退役所指的目標單仍有持倉或掛單"}
        for (held_identity, trade, entry_time), holding in held.items():
            if held_identity != identity or holding["target_seq"] >= book["seq"]:
                continue
            # A new shadow observation may legitimately reuse a target only
            # while that target is valid and still matches the full projection.
            for as_of, snapshot, row_seq in interim[(pipe, identity, trade, parse_iso(entry_time))]:
                instant = parse_iso(as_of)
                if not cut <= instant <= parse_iso(book["shadow"]["as_of"]):
                    continue
                coverage = next((b for _, source, b in reversed(matched.values())
                                 if source == identity and parse_iso(b["shadow"]["as_of"]) <= instant), prior)
                try:
                    valid = (coverage and parse_iso(coverage["valid_until"]) > instant and
                             _project({**coverage, "as_of_bar": as_of}, snapshot) == coverage["positions"])
                except (KeyError, TypeError, ValueError, _Unmappable):
                    valid = False
                if not valid:
                    return {**case, "reason": "退役期間的持倉或保護價變更缺少相符的有效目標",
                            "evidence": [holding, {"shadow_seq": row_seq}]}
                if instant > parse_iso(holding["last_held_at"]):
                    holding = {**holding, "last_held_at": as_of, "last_shadow_seq": row_seq}
            for close_seq, closed in exits[(pipe, identity, trade)]:
                if parse_iso(closed["entry_time"]) != parse_iso(entry_time):
                    continue
                if parse_iso(closed["exit_time"]) < parse_iso(holding["last_held_at"]):
                    return {**case, "result": "未通過", "reason": "出場時間早於仍持有同一筆倉位的影子快照",
                            "evidence": [holding, {"close_record_seq": close_seq}]}
                if (cut <= parse_iso(closed["exit_time"]) <= parse_iso(book["shadow"]["as_of"])
                        and book["shadow"]["n_closed"] >= trade and not unknown):
                    return {**case, "result": "通過", "reason": "原倉持續受管，平倉成交、空目標與退役回執相符",
                            "evidence": [holding, {"close_record_seq": close_seq, "target_seq": book["seq"],
                                                  "shadow_seq": shadow_seq, "retired_event_seq": done["outbox_seq"]}]}
    return {**case, "reason": "缺少相符的原倉出場成交、空目標、執行快照或最後退役回執"}


def check(directory, *, pipeline=None, version=None, rule=None, after_seq=None):
    selected = {k: [] for k in CHANGES if rule is None or k == rule}
    try:
        end = cursor_at(directory / "cursor.json")
        if after_seq is not None and (type(after_seq) is not int or not 0 <= after_seq <= end["seq"]):
            raise EvidenceError("觀察起點須介於零與已回傳的尾號之間")
        events, books, first_seq = _returned(directory, end, pipeline)
        if after_seq is not None and first_seq is not None and first_seq > after_seq + 1:
            raise EvidenceError("觀察起點早於現存回傳紀錄，無法確認期間的全部交接")
        snaps, exits, interim = _shadow(directory, end, books)
        for pipe, audit_events in events.items():
            changes = sorted((e for e in audit_events if e["event"] == "entry_effective" and
                              e["detail"].get("change") in {"added", "revived", "removed"}),
                             key=lambda e: (parse_iso(e["at"]), e["outbox_seq"]))
            done = [e for e in audit_events if e["event"] == "retired_done"]
            for i, event in enumerate(changes):
                key = event["detail"]["change"]
                key = "added" if key == "revived" else key
                if key not in selected or (version is not None and event["version"] != version):
                    continue
                stop = parse_iso(changes[i + 1]["at"]) if i + 1 < len(changes) else float("inf")
                selected[key].append(_case(pipe, event, stop, done, books[pipe], snaps, exits, interim))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"result": "未驗", "reason": f"回傳證據無法核實（{exc}）"}
    rules = {}
    for key, cases in selected.items():
        outcomes = {c["result"] for c in cases}
        result = "未通過" if "未通過" in outcomes else "通過" if outcomes == {"通過"} else "未驗"
        rules[key] = {"name": CHANGES[key], "result": result, "cases": cases}
        if not cases:
            rules[key]["reason"] = "缺少符合條件的正式條目生效事件"
    outcomes = {r["result"] for r in rules.values()}
    report = {"host": directory.name, "through_seq": end["seq"], "rules": rules,
              "result": "未通過" if "未通過" in outcomes else "通過" if outcomes == {"通過"} else "未驗"}
    if after_seq is not None:
        # Keep the historical verdict and the complete evidence chain, including
        # positions held before the restart. A new segment is not a fresh pass.
        counts = {}
        for key, group in rules.items():
            cases = [c for c in group["cases"] if c["effective_event_seq"] > after_seq]
            counts[key] = {"changes": len(cases),
                           "passed": sum(c["result"] == "通過" for c in cases),
                           "failed": sum(c["result"] == "未通過" for c in cases),
                           "unverified": sum(c["result"] == "未驗" for c in cases)}
        report["observation"] = {"after_seq": after_seq, "through_seq": end["seq"], "rules": counts}
    return report
