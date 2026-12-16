"""Mac 暫停回傳、固定復連時工作站尾號，逐行核對鏡像和影子帳本。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import ExitStack

from ..edge import shadow_protocol as sp
from ..edge.filelock import FileLock
from ..edge.outbox import atomic_write_json, decode_body, iso, parse_iso
from ..edge.pull_drill import CONTROL, DIR, RUN_ID, read_control, read_object
from ..shadow.edge_apply import active_alarm, read_registry, target_dir
from .edge_evidence import EvidenceError, cursor_at, host_directory, records

DAY = 24 * 3600
FRESH = 90


class Incomplete(EvidenceError):
    pass


class Applying(EvidenceError):
    pass


def _lanes(host, root):
    return {pipe: entry for pipe, entry in read_registry(root).items() if entry["host"] == host}


def _alarms(directory, lanes):
    if (directory / "alarm.json").exists():
        raise EvidenceError("寄件匣有拉取告警")
    alarms = read_object(directory / "shadow_alarm.json", optional=True)
    for pipe, entry in lanes.items():
        if active_alarm(alarms, pipe, entry):
            raise EvidenceError(f"{pipe} 有影子併帳告警")


def preflight(directory, root, now):
    result = {"host": directory.name, "duration_seconds": DAY, "ok": False,
              "action": "暫停這台工作站的 Mac 回傳，結束時恢復", "pipelines": []}
    try:
        status = read_object(directory / "pull_status.json")
        if status.get("host") != directory.name or status.get("outage_drill_version") != 1:
            raise EvidenceError("Mac 拉取程序尚未回報支援這個演練")
        if status.get("state") != "connected" or not 0 <= now - parse_iso(status.get("last_contact")) <= FRESH:
            raise EvidenceError("缺少近期的拉取連線")
        head = status.get("remote_last_seq")
        cursor = cursor_at(directory / "cursor.json")
        applied = cursor_at(directory / "shadow_apply.json")
        if type(head) is not int or head < 0 or min(cursor["seq"], applied["seq"]) < head:
            raise EvidenceError("演練前拉取與影子併帳還沒有追上最近回報的尾號")
        if applied.get("pending_groups") != []:
            raise EvidenceError("演練前尚有待併影子分片，或未回報分片狀態")
        lanes = _lanes(directory.name, root)
        result["pipelines"] = sorted(lanes)
        if not lanes or any(e["phase"] == "handover" for e in lanes.values()):
            raise EvidenceError("缺少已登記的影子，或影子正在交接")
        _alarms(directory, lanes)
        for name, entry in lanes.items():
            ledger = target_dir(root, directory.parent, name, entry) / "ledger.sqlite3"
            with sp.connect_ro(ledger) as db:
                sp.identity(db)
        if read_control(directory / DIR).get("phase") in {"pause", "resume"}:
            raise EvidenceError("本工作站已有未結束的斷網演練")
        result.update(ok=True, registry=lanes, cursor_seq=cursor["seq"], remote_last_seq=head)
    except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
        result["reason"] = str(exc)
    return result


def start(directory, root, now):
    plan = preflight(directory, root, now)
    if not plan["ok"]:
        return plan
    state_dir = directory / DIR
    with FileLock(state_dir / ".command.lock"):
        if read_control(state_dir).get("phase") in {"pause", "resume"}:
            raise EvidenceError("本工作站已有未結束的斷網演練")
        run = uuid.uuid4().hex
        request = {"id": run, "host": directory.name, "phase": "pause", "requested_at": iso(now),
                   "registry": plan["registry"], "shadow_dir": str(root.resolve())}
        atomic_write_json(state_dir / run / "start.json", request)
        atomic_write_json(state_dir / CONTROL, request)
    return status(directory, now)


def status(directory, now):
    state_dir = directory / DIR
    request = read_control(state_dir)
    if not request:
        return {"phase": "idle", "host": directory.name}
    run_dir = state_dir / request["id"]
    if request["phase"] == "finished":
        return read_object(run_dir / "result.json")
    report = {"id": request["id"], "host": directory.name, "phase": request["phase"],
              "requested_at": request["requested_at"], "released_at": request.get("released_at")}
    for name in ("paused", "head", "caught"):
        report[name] = read_object(run_dir / f"{name}.json", optional=True) or None
    if report["paused"]:
        end = parse_iso(request["released_at"]) if report["released_at"] else now
        report["offline_seconds"] = end - parse_iso(report["paused"]["at"])
    if report["caught"]:
        report["catchup_seconds"] = parse_iso(report["caught"]["at"]) - parse_iso(request["released_at"])
    return report


def _check_shadow(db, name, rec, lane):
    obj = sp.parse_body(rec["kind"], decode_body(rec))
    if obj["pipeline"] != name or any(obj[k] != v for k, v in lane["identity"].items()):
        raise EvidenceError(f"{name} 回傳管道或帳本指紋不同")
    base = obj["base"]
    if lane["after"] is not None and base != lane["after"]:
        raise EvidenceError(f"{name} 影子增量起點不連續，第 {rec['seq']} 筆")
    if rec["kind"] == sp.KIND_STATUS:
        if lane["parts"]:
            raise EvidenceError(f"{name} 狀態記錄切斷了增量分片")
        lane.update(after=base, last_status=obj["status"])
        return
    if obj["part"] != len(lane["parts"]):
        raise EvidenceError(f"{name} 影子分片缺漏、重複或跨越核對起點")
    if lane["parts"] and lane["parts"][0]["base"] != base:
        raise EvidenceError(f"{name} 同一組影子分片起點不同")
    lane["parts"].append(obj)
    if not obj["final"]:
        return
    bars = [bar for part in lane["parts"] for bar in part["bars"]]
    ledger, skips = obj["ledger"], obj["skips"]
    sp.check_continuity(base, ledger)
    if not sp.rows_match(db, base, bars, ledger, skips):
        raise EvidenceError(f"{name} 回傳原始行與 Mac 帳本不同，第 {rec['seq']} 筆")
    lane.update(after=sp.expected_after(base, bars, ledger, skips), last_status=obj["status"])
    lane["rows"] += len(bars) + len(ledger) + len(skips)
    lane["groups"] += 1
    lane["parts"].clear()


def _audit(directory, root, request, report, applied):
    baseline, head = report["paused"], report["caught"]
    lanes = request["registry"]
    if str(root.resolve()) != request["shadow_dir"] or _lanes(directory.name, root) != lanes:
        raise EvidenceError("演練前後的影子目錄、登記管道、階段或所屬工作站不同")
    _alarms(directory, lanes)
    report["mirrored_records"] = 0
    report["records_during_outage"] = 0
    paused_at, released_at = parse_iso(baseline["at"]), parse_iso(request["released_at"])
    with ExitStack() as stack:
        states, dbs = {}, {}
        for name, entry in lanes.items():
            path = target_dir(root, directory.parent, name, entry) / "ledger.sqlite3"
            db = dbs[name] = stack.enter_context(sp.connect_ro(path))
            db.execute("BEGIN")
            states[name] = {"identity": sp.identity(db), "after": None, "last_status": None,
                            "rows": 0, "groups": 0, "offline_groups": 0, "parts": []}
        for rec in records(directory, applied, anchor=baseline):
            if rec["seq"] > head["seq"]:
                # Keep the original outage range fixed, but compare the
                # database against all changes through this applied cursor.
                if rec["kind"] in sp.KINDS and rec["path"] in lanes:
                    name = rec["path"]
                    lane = states[name]
                    if "window" not in lane:
                        lane["window"] = lane["rows"], lane["groups"], bool(lane["parts"])
                    _check_shadow(dbs[name], name, rec, lane)
                continue
            if rec["seq"] == head["seq"] and rec["h"] != head["h"]:
                raise EvidenceError("影子游標的前綴與首次追平尾筆不同")
            report["mirrored_records"] += 1
            during = paused_at <= parse_iso(rec["at"]) <= released_at
            report["records_during_outage"] += int(during)
            if rec["kind"] in sp.KINDS and rec["path"] in lanes:
                name = rec["path"]
                lane = states[name]
                previous = lane["groups"]
                _check_shadow(dbs[name], name, rec, lane)
                if during:
                    lane["offline_groups"] += lane["groups"] - previous
        if report["mirrored_records"] != head["seq"] - baseline["seq"]:
            raise EvidenceError("已回傳筆數與演練序號區間不同")
        report["shadow"] = {}
        latest = cursor_at(directory / "shadow_apply.json")
        for name, lane in states.items():
            after = lane["after"]
            rows, groups, partial = lane.get("window", (lane["rows"], lane["groups"], bool(lane["parts"])))
            report["shadow"][name] = {"matched_rows": rows, "matched_commits": groups,
                                      "commits_during_outage": lane["offline_groups"]}
            if partial or not rows or not lane["offline_groups"]:
                raise Incomplete(f"{name} 缺少斷網期間完整的影子增量可供核對")
            have = sp.counts(dbs[name])
            if have != after or sp.status_text(dbs[name]) != lane["last_status"]:
                if latest["seq"] > applied["seq"] or cursor_at(directory / "cursor.json")["seq"] > applied["seq"]:
                    raise Applying("併帳器正在處理尾號以後的記錄，再核對同一範圍")
                raise EvidenceError(f"{name} 核對尾號上的行數或執行快照不同")
    rejected = directory / "rejected.jsonl"
    if rejected.is_file():
        with rejected.open("rb") as stream:
            if any(baseline["seq"] < json.loads(row)["seq"] <= head["seq"] for row in stream if row.strip()):
                raise EvidenceError("演練區間有 Mac 接收端拒收的回傳記錄")
    report["missing_records"] = report["duplicate_records"] = 0


def finish(directory, root, now):
    state_dir = directory / DIR
    if not state_dir.is_dir():
        raise EvidenceError("這台工作站尚未開始演練")
    with FileLock(state_dir / ".command.lock"):
        damaged = False
        try:
            request = read_control(state_dir)
        except ValueError:
            request, damaged = {}, True
        if not request:
            # 控制檔遺失或毀損後，僅在能辨認唯一未結案的開始意圖時解除，中斷的演練不能通過。
            candidates = [p for p in state_dir.iterdir() if RUN_ID.fullmatch(p.name) and
                          (p / "start.json").is_file() and not (p / "result.json").is_file()]
            if len(candidates) != 1:
                raise EvidenceError("缺少可唯一辨認的進行中演練")
            request = read_object(candidates[0] / "start.json")
            if request.get("id") != candidates[0].name or request.get("host") != directory.name:
                raise EvidenceError("開始意圖與工作站不符")
            damaged = True
        if request["phase"] == "finished":
            return status(directory, now)
        if request["phase"] == "pause":
            request.update(phase="resume", released_at=iso(now))
            atomic_write_json(state_dir / CONTROL, request)
        try:
            report = status(directory, now)
            fault = read_object(state_dir / "control_error.json", optional=True)
            interrupted = damaged or (state_dir / request["id"] / "interrupted.json").exists() or (
                fault and fault.get("id") in {None, request["id"]} and
                parse_iso(fault["at"]) >= parse_iso(request["requested_at"]))
        except (ValueError, OSError, TypeError, KeyError):
            report = {"id": request["id"], "host": directory.name, "released_at": request["released_at"]}
            interrupted = True
        if interrupted:
            result, reason = "未驗", "演練控制或回執曾中斷，Mac 回傳已解除暫停"
        elif not report["paused"]:
            result, reason = "未驗", "在拉取程序確認暫停以前已要求恢復"
        elif report["caught"] is None:
            head = report["head"]
            if head and cursor_at(directory / "cursor.json")["seq"] > head["seq"]:
                if (state_dir / request["id"] / "caught.json").is_file():
                    return {**report, "result": "等待", "reason": "重新讀取剛收到的追平回執"}
                result, reason = "未驗", "游標已越過復連尾號，缺少實際追平時刻"
            else:
                return {**report, "result": "等待", "reason": "等首次復連的尾號與回傳追平回執"}
        else:
            try:
                _alarms(directory, request["registry"])
                applied = cursor_at(directory / "shadow_apply.json")
                head = report["head"]
                if head and (head.get("cursor_seq"), head.get("cursor_h")) != (
                        report["paused"]["seq"], report["paused"]["h"]):
                    raise EvidenceError("首次復連前游標已在暫停期間改動")
                if not head or head["seq"] != report["caught"]["seq"]:
                    raise EvidenceError("復連尾號和追平回執不符")
                if (applied["seq"] < head["seq"] or "pending_groups" not in applied
                        or (applied["seq"] == head["seq"] and applied["pending_groups"])):
                    return {**report, "result": "等待", "reason": "影子併帳尚未追平或仍有未收齊分片"}
                if applied["seq"] == head["seq"] and applied["h"] != report["caught"]["h"]:
                    raise EvidenceError("影子併帳游標雜湊與追平尾筆不同")
                report["shadow_confirmed_through_seq"] = applied["seq"]
                # 併帳器可能一次跨過復連尾號。只知道這批在該次存檔前已追平。
                report["shadow_catchup_upper_bound_seconds"] = max(
                    0, parse_iso(applied["updated_at"]) + 1 - parse_iso(request["released_at"]))
                if head["seq"] <= report["paused"]["seq"]:
                    raise Incomplete("斷網期間未觀察到可補傳的新增記錄")
                _audit(directory, root, request, report, applied)
                if report["offline_seconds"] < DAY or report["catchup_seconds"] < 0:
                    result, reason = "未驗", "實際暫停未滿 24 小時或時鐘倒退"
                else:
                    result, reason = "通過", "已補齊復連尾號，鏡像逐號唯一，所有登記影子的增量與帳本一致"
            except Applying as exc:
                return {**report, "result": "等待", "reason": str(exc)}
            except (Incomplete, FileNotFoundError) as exc:
                result, reason = "未驗", str(exc)
            except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
                result, reason = "未通過", str(exc)
        report.update(phase="finished", result=result, reason=reason, verified_at=iso(now))
        atomic_write_json(state_dir / request["id"] / "result.json", report)
        atomic_write_json(state_dir / CONTROL, {**request, "phase": "finished"})
        return report
