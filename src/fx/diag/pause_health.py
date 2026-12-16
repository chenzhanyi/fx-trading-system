"""總台與控制台共用的斷網演練回執驗證。"""
from __future__ import annotations

import re

from ..edge.outbox import parse_iso
from ..edge.pull_drill import DIR, read_control, read_object
from .edge_evidence import cursor_at
from .outage_drill import DAY


def pause_health(base, report, now):
    """共用演練回執與游標核驗，避免把失效的暫停訊息當成正常。"""
    directory = base / DIR
    try:
        control = read_control(directory)
        if control.get("phase") != "pause" or report.get("outage_drill_version") != 1:
            return "uncertain", "拉取仍回報演練暫停，目前的控制檔無法確認這次暫停"
        run = directory / control["id"]
        requested = parse_iso(control["requested_at"])
        fault = read_object(directory / "control_error.json", optional=True)
        if (run / "interrupted.json").exists() or (
                fault and fault.get("id") in {None, control["id"]} and parse_iso(fault["at"]) >= requested):
            return "uncertain", "斷網演練曾中斷，請核對拉取狀態"
        paused = cursor_at(run / "paused.json")
        cursor = cursor_at(base / "cursor.json")
        since = parse_iso(paused["at"])
        if (not requested <= since <= parse_iso(report["updated_at"]) <= now
                or type(report.get("cursor_seq")) is not int or report["cursor_seq"] != paused["seq"]
                or (cursor["seq"], cursor["h"]) != (paused["seq"], paused["h"])
                or not re.fullmatch(r"[a-f0-9]{64}", cursor["h"])):
            return "uncertain", "斷網演練的暫停回執與目前拉取時刻或游標不符"
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        return "uncertain", "斷網演練的暫停回執無法核實"
    if now - since >= DAY:
        return "degraded", "斷網演練已滿 24 小時，總台仍暫停拉取，請核對恢復進度"
    return "drill_paused", "斷網演練中，總台已暫停拉取，工作站仍可獨立執行"
