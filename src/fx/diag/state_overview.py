"""Read the Mac's workstation records without contacting or advancing any service."""
from __future__ import annotations

import argparse
import json
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

from ..shadow.readonly import LedgerReadError, pipeline_ids, read_pipeline

STATUS_LABELS = {"normal": "正常", "lagging": "落後", "error": "異常"}
SEVERITY = {"normal": 0, "lagging": 1, "error": 2}
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}")
PIPELINE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
PULL_SILENCE_S = 30  # fx.edge.pull.SESSION_SILENCE_S
FUTURE_TOLERANCE_S = 60
SEND_STATES = {"sending": "可送單", "dry": "暫不送單", "disabled": "送單已關閉",
               "no_book": "等待帳戶快照", "real_unarmed": "真倉未開啟"}
SHADOW_STATES = {"current": "已追平", "waiting": "等候行情", "stale": "行情落後",
                 "paused": "已暫停", "error": "帳本異常", "gap": "等候補齊行情", "closed": "休市"}
# These fields can contain raw exception messages, command lines, private paths or multiline keys.
PRIVATE_TEXT = re.compile(r"[/\\]|[\x00-\x1f\x7f]|(?:token|secret|passw(?:or)?d|api.?key|private.?key|"
                          r"authorization|bearer|credential|cookie|session[_-]?id|-----BEGIN|"
                          r"令牌|密碼|口令|權杖|金鑰|私鑰|憑證)|[A-Za-z0-9_+=-]{32,}|"
                          r"\b(?:\d{1,3}\.){3}\d{1,3}\b", re.I)
HIDDEN = "訊息含連線或私密資料，請在本機查看"


def _message(value):
    if not isinstance(value, str) or not value.strip():
        return None
    if PRIVATE_TEXT.search(value):
        return HIDDEN
    return value.strip()[:200]


def _number(value):
    return value if type(value) is int and value >= 0 else None


def _utc(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (OverflowError, ValueError):
        return None


def _iso(stamp):
    return stamp.isoformat().replace("+00:00", "Z") if stamp is not None else None


class _Check:
    """Keep separate failures local to each workstation and section."""
    def __init__(self, root):
        self.root = root
        self.status = "normal"
        self.reason = None

    def flag(self, status, reason):
        if SEVERITY[status] > SEVERITY[self.status]:
            self.status, self.reason = status, reason

    def result(self, when_normal, **fields):
        return {"status": self.status, "reason": self.reason or when_normal, **fields}

    def checked_path(self, path, *, directory=False):
        cur = self.root
        for part in path.relative_to(self.root).parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError("linked source")
        mode = path.stat().st_mode
        if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
            raise ValueError("invalid source type")
        return path

    def object(self, path, label):
        try:
            with self.checked_path(path).open("rb") as src:
                obj = json.load(src)
            if not isinstance(obj, dict):
                raise ValueError
            return obj
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError):
            self.flag("error", f"{label}無法讀取")
            return {}

    def station_record(self, path, label, id_key, host):
        obj = self.object(path, label)
        if id_key in obj and obj[id_key] != host:
            self.flag("error", f"{label}的工作站代號不符")
            return {}
        return obj

    def directories(self, path):
        try:
            return {p.name for p in self.checked_path(path, directory=True).iterdir()
                    if HOST.fullmatch(p.name) and not p.is_symlink() and p.is_dir()}
        except FileNotFoundError:
            return set()
        except (OSError, ValueError):
            self.flag("error", "工作站登記目錄無法讀取")
            return set()

    def freshness(self, value, now, max_age, label):
        stamp = _utc(value)
        if stamp is None:
            self.flag("lagging" if value is None else "error", f"{label}尚未回報或時間無效")
        elif (stamp - now).total_seconds() > FUTURE_TOLERANCE_S:
            self.flag("error", f"{label}晚於總台時鐘")
        elif (now - stamp).total_seconds() > max_age:
            self.flag("lagging", f"{label}已超過 {max_age} 秒")
        return _iso(stamp)


def _pull(root, base, now, *, market_only=False):
    check = _Check(root)
    # The status and cursor are separate atomic files. The live cursor can advance after a heartbeat.
    reported = check.station_record(base / "pull_status.json", "拉取回報", "host", base.name)
    cursor = check.object(base / "cursor.json", "拉取進度")
    try:
        check.checked_path(base / "alarm.json")
        alarm = True
    except FileNotFoundError:
        alarm = False
    except (OSError, ValueError):
        alarm = None
        check.flag("error", "拉取告警無法讀取")
    state = reported.get("state")
    pos, remote = _number(cursor.get("seq")), _number(reported.get("remote_last_seq"))
    status_pos = _number(reported.get("cursor_seq"))
    if (market_only and state == "connected" and reported.get("host") == base.name
            and status_pos == remote == 0 and not (base / "cursor.json").exists()):
        # 首筆真實記錄到達前不建立 cursor.json。兩端確實同為空，才能判為已追平。
        pos = 0
    last_error = _message(reported.get("last_error"))
    if alarm or state in ("alarm", "stopped"):
        check.flag("error", "拉取已停止或有未解除的告警")
    if state == "drill_paused":
        check.flag("lagging", "斷網演練中，總台暫停拉取，待恢復後核對追平進度")
    elif state and state not in ("starting", "connected", "alarm", "stopped", "backoff"):
        check.flag("error", "無法識別拉取狀態")
    if (cursor and pos is None) or (reported.get("remote_last_seq") is not None and remote is None):
        check.flag("error", "拉取進度格式有誤")
    if pos is not None and status_pos is not None and pos < status_pos:
        check.flag("error", "本機進度早於已保存的拉取回報")
    if state == "drill_paused":
        remote = None  # The last pre-drill heartbeat cannot prove the current remote tip.
    lag = max(0, remote - pos) if remote is not None and pos is not None else None
    if state == "backoff" or last_error:
        check.flag("lagging", "工作站連線待恢復" if state == "backoff" else "工作站有最近的拉取錯誤")
    if not reported or state != "connected" or pos is None or remote is None:
        check.flag("lagging", "等候工作站連線或完整的拉取進度")
    elif lag:
        check.flag("lagging", f"仍有 {lag} 筆回傳待拉取")
    contact = check.freshness(reported.get("last_contact"), now, PULL_SILENCE_S, "最後聯絡")
    extra = {}
    if market_only and state == "connected" and reported.get("host") == base.name:
        at = _utc(reported.get("market_at"))
        if not at or not 0 <= (now - at).total_seconds() <= PULL_SILENCE_S:
            check.flag("lagging", "等待接收器回報")
        elif reported.get("market") == "receiver_stopped":
            check.flag("error", "工作站行情接收器未啟動")
        elif reported.get("market") == "mt4_stopped":
            check.flag("lagging", "回傳已連線，MT4 未啟動")
        elif reported.get("market") != "listening" or remote == 0:
            check.flag("lagging", "等待工作站行情心跳")
        if reported.get("assisted") is True:
            extra["assisted"] = True
    return check.result("已追平工作站回報的進度", cursor_seq=pos, remote_last_seq=remote, lag=lag,
                        last_contact=contact, last_error=last_error, alarm=alarm, **extra)


def _pipeline(root, name, entry, alarms, now):
    check = _Check(root)
    latest = state = mirror_latest = None
    phase = entry.get("phase")
    if phase == "handover":
        check.flag("lagging", "帳本正在交接")
    alarm = alarms.get(name)
    if isinstance(alarm, dict) and entry.get("since") and alarm.get("since") == entry["since"]:
        check.flag("error", "這次交接的帳本有併帳告警")
    try:
        evidence = read_pipeline(root / "shadow", name)
        latest = _utc(evidence["latest_bar"])
        state = evidence.get("state")
        if not isinstance(state, (str, type(None))):
            check.flag("error", "影子帳本的狀態格式有誤")
            state = None
        if state == "error":
            check.flag("error", "影子帳本回報異常")
        elif state in ("gap", "stale", "paused", "waiting"):
            check.flag("lagging", SHADOW_STATES[state])
        elif state is None:
            check.flag("lagging", "帳本尚未回報狀態")
        elif state not in ("current", "closed"):
            check.flag("error", "無法識別影子帳本的狀態")
        if latest is None:
            check.flag("lagging", "帳本尚無行情")
        elif (latest - now).total_seconds() > FUTURE_TOLERANCE_S:
            check.flag("error", "帳本的最新行情晚於總台時鐘")
    except LedgerReadError:
        check.flag("error", "影子帳本無法取得一致的唯讀快照")
    if phase == "parallel":
        # The official ledger is still Mac-owned while this workstation has a comparison copy.
        try:
            mirror = root / "edge" / entry["host"] / "shadow"
            check.checked_path(mirror, directory=True)
            comparison = read_pipeline(mirror, name)
            mirror_latest = _utc(comparison["latest_bar"])
            if latest != mirror_latest:
                check.flag("lagging", "工作站對照帳本與本機最新行情時間不同")
        except FileNotFoundError:
            check.flag("lagging", "尚無工作站對照帳本")
        except (LedgerReadError, OSError, ValueError):
            check.flag("error", "工作站對照帳本無法讀取")
    normal = "休市，已保存最後行情" if state == "closed" else "已讀取帳本最新行情"
    return check.result(normal, id=name, phase=phase, state=SHADOW_STATES.get(state),
                        latest_bar=_iso(latest), parallel_bar=_iso(mirror_latest))


def _shadow(root, base, pipelines, cursor, now, edge):
    check = _Check(root)
    applied = pending = None
    alarms = {}
    if edge:
        snapshot = check.object(base / "shadow_apply.json", "影子併帳進度")
        alarms = check.object(base / "shadow_alarm.json", "影子併帳告警")
        applied = _number(snapshot.get("seq"))
        groups = snapshot.get("pending_groups")
        if isinstance(groups, list) and all(isinstance(name, str) and PIPELINE.fullmatch(name) for name in groups):
            pending = groups
        if snapshot and (applied is None or pending is None):
            check.flag("error", "影子併帳進度格式有誤")
    rows = [_pipeline(root, name, entry, alarms, now) for name, entry in sorted(pipelines.items())]
    for row in rows:
        check.flag(row["status"], f"{row['id']}，{row['reason']}")
    lag = cursor - applied if applied is not None and cursor is not None and applied <= cursor else None
    if edge:
        if applied is not None and cursor is not None and applied > cursor:
            # edge.pull flushes the mirror *before* advancing cursor.json. An applier can see it first.
            check.flag("lagging", "併帳已讀到較新的回傳，等候拉取進度核對")
        elif pending:
            check.flag("lagging", f"有 {len(pending)} 組帳本資料仍待收齊")
        elif lag:
            check.flag("lagging", f"尚有 {lag} 筆回傳待核對")
        elif applied is None or cursor is None:
            check.flag("lagging", "尚未取得可核對的併帳與拉取進度")
    return check.result("併帳已追平拉取進度" if edge else "已讀取本機管理的影子帳本",
                        applied_seq=applied, cursor_seq=cursor, lag=lag, pending_groups=pending,
                        pending_group_count=len(pending) if pending is not None else None, pipelines=rows)


def _repeat_shas(check, base, rejected, active, staged):
    """鏡像 state 的拒收紀錄沒有 SHA，按事件時間回查同站、同版、同內容的受理及重送。"""
    candidates = {}
    for v in (active, staged):
        row = rejected.get(v)
        if not isinstance(row, dict) or not row.get("at"):
            continue
        reasons = row.get("reasons")
        version_check = (rf"版本 {v} (?:正在生效中，等它全部生效（active）後再送|"
                         r"不大於本機已收過的最大版本 \d+（退回後要重新核准成新版本）)")
        # 已生效之後再送，舊包內的 prev_version 也會與當前版不符。
        if (isinstance(reasons, list) and all(isinstance(r, str) for r in reasons)
                and any(re.fullmatch(version_check, r) for r in reasons)
                and all(re.fullmatch(version_check, r) or
                        re.fullmatch(rf"prev_version=\d+ 不等於本機目前生效版本 {v}", r) for r in reasons)):
            candidates[v] = row
    if not candidates:
        return {}
    accepted, refused = {}, {}
    try:
        with check.checked_path(base / "packages" / "events.jsonl").open("rb") as stream:
            for line in stream:
                if not line.strip():
                    continue
                ev = json.loads(line)
                if not isinstance(ev, dict) or ev.get("workstation") != base.name:
                    continue
                v = _number(ev.get("version"))
                if v not in candidates:
                    continue
                sha = ev.get("package_sha256")
                if ev.get("event") in ("staged", "active"):
                    accepted[v] = sha
                elif ev.get("event") == "rejected" and ev.get("at") == candidates[v]["at"]:
                    if ev.get("reasons") == candidates[v]["reasons"]:
                        refused[v] = sha
    except (OSError, ValueError, RecursionError):
        return {}  # 缺證據，保留原拒收告警
    return {v: sha for v, sha in refused.items() if isinstance(sha, str)
            and re.fullmatch(r"[0-9a-f]{64}", sha) and sha == accepted.get(v)}


def _versions(check, path, rejected, repeats):
    """Use successful Mac pushes in append order, including rollbacks from the expected version."""
    expected = latest_push = None
    refused = False
    try:
        with check.checked_path(path).open("rb") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    if not line.endswith(b"\n"):
                        check.flag("lagging", "最後一筆推送紀錄仍待寫完")
                        break
                    raise
                if not isinstance(record, dict):
                    raise ValueError
                if record.get("workstation", path.parent.name) != path.parent.name:
                    check.flag("error", "總台推送紀錄的工作站代號不符")
                    continue
                kind = record.get("kind")
                if kind == "package":
                    version = _number(record.get("version"))
                    if version is None or version == 0:
                        raise ValueError
                    latest_push = version
                    refused = version in rejected and (version not in repeats or
                                                        record.get("package_sha256") != repeats[version])
                    if not refused:
                        expected = version
                    elif expected is None:
                        expected = 0
                elif kind == "control" and record.get("action", "rollback") == "rollback":
                    old, new = _number(record.get("from")), _number(record.get("to"))
                    if old is None or new is None:
                        raise ValueError
                    if old == expected:
                        expected = new
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError):
        check.flag("error", "總台推送紀錄無法讀取")
    return expected, latest_push, refused


def _packages(root, base, host):
    check = _Check(root)
    state = check.station_record(base / "packages" / "state.json", "工作站策略包回報", "workstation", host)
    rejected = state.get("rejected", {})
    if not isinstance(rejected, dict):
        check.flag("error", "策略包拒收紀錄格式有誤")
        rejected = {}
    rejected = {int(k): v for k, v in rejected.items() if re.fullmatch(r"[0-9]{1,18}", k)}
    active = _number(state.get("active_version"))
    staged = _number(state.get("staged_version"))
    repeats = _repeat_shas(check, base, rejected, active, staged)
    expected, pushed, refused = _versions(check, root / "packages" / host / "pushes.jsonl", rejected, repeats)
    accepted = max(_number(state.get("accepted_max")) or 0, active or 0, staged or 0)
    # 回退後目前生效的版本可能小於歷史最高受理版。它的新拒收仍須告警。
    current_rejection = refused and (pushed in (active, staged) or pushed >= accepted)
    if state.get("alerts") or state.get("control_rejected") or current_rejection:
        check.flag("error", "工作站回報策略包告警或拒收")
    elif (state and active is None) or (state.get("staged_version") is not None and staged is None):
        check.flag("error", "工作站回報的版本格式有誤")
    elif expected is None or active is None:
        check.flag("lagging", "缺少總台推送紀錄或工作站生效回報")
    elif staged is not None:
        check.flag("lagging", f"工作站第 {staged} 版待生效")
    elif active != expected:
        check.flag("lagging", f"總台預期第 {expected} 版，工作站回報第 {active} 版")
    return check.result("總台預期與工作站生效版本相符", expected_version=expected, active_version=active,
                        pushed_version=pushed, staged_version=staged, updated_at=_iso(_utc(state.get("updated_at"))))


def _event_time(check, path):
    # Edge limits an event body to 64 KiB. Read enough for two whole records even with wrappers.
    try:
        with check.checked_path(path).open("rb") as src:
            length = src.seek(0, 2)
            offset = max(0, length - 256 * 1024)
            src.seek(offset)
            if offset:
                src.readline(256 * 1024)
            tail = src.read(256 * 1024)
        lines = [line for line in tail.splitlines() if line.strip()]
        for index, line in enumerate(reversed(lines)):
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                if index == 0 and not tail.endswith(b"\n"):
                    check.flag("lagging", "最後一筆網關事件仍待寫完")
                    continue
                raise
            if isinstance(event, dict) and event.get("workstation", path.parent.parent.name) != path.parent.parent.name:
                check.flag("error", "網關事件的工作站代號不符")
                return None
            stamp = _utc(event.get("at")) if isinstance(event, dict) else None
            if stamp is None:
                raise ValueError
            return _iso(stamp)
        if offset:
            raise ValueError
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError):
        check.flag("error", "最後一筆網關事件無法讀取")
    return None


def _gateway(root, base, now, summary_age):
    check = _Check(root)
    snapshot = check.station_record(base / "gateway" / "latest.json", "網關摘要", "workstation", base.name)
    event_at = _event_time(check, base / "gateway" / "events.jsonl")
    if event_at and (_utc(event_at) - now).total_seconds() > FUTURE_TOLERANCE_S:
        check.flag("error", "網關事件晚於總台時鐘")
    state = snapshot.get("send_state")
    state = state if isinstance(state, str) and state in SEND_STATES else None
    login = _number(snapshot.get("login"))
    reasons = snapshot.get("gate_reasons") or []
    reports = snapshot.get("alerts") or []
    positions = snapshot.get("positions")
    held = orders = None
    if isinstance(positions, list):
        kinds = [p.get("type") for p in positions if isinstance(p, dict)]
        if len(kinds) == len(positions) and all(type(t) is int and 0 <= t <= 5 for t in kinds):
            held = sum(t in (0, 1) for t in kinds)
            orders = len(kinds) - held
    if not isinstance(reasons, list) or not isinstance(reports, list):
        reasons, reports = [], []
        check.flag("error", "網關回報的閘門或告警格式有誤")
    reasons = list(filter(None, map(_message, [*reasons, snapshot.get("ready_note"), snapshot.get("new_risk_block")])))
    label = _message(snapshot.get("send_label")) or SEND_STATES.get(state)
    if state == "dry" and label and label not in reasons:
        reasons.append(label)
    alerts = [{"at": _iso(_utc(a.get("at"))), "message": _message(a.get("msg"))}
              for a in reports if isinstance(a, dict) and _message(a.get("msg"))]
    if snapshot and (not login or state is None or held is None):
        check.flag("error", "網關回報的帳號、送單狀態或持倉數無法核實")
    if snapshot.get("current") is False:
        check.flag("error", "網關摘要並非目前登入的帳戶")
    at = check.freshness(snapshot.get("at"), now, summary_age, "帳戶回報")
    if not snapshot or state == "no_book":
        check.flag("lagging", "等候工作站的帳戶快照")
    elif state == "dry" or snapshot.get("ready") is False or snapshot.get("new_risk_block"):
        check.flag("error", "工作站回報交易受限，請查看閘門原因")
    normal = "帳戶摘要已更新" if event_at else "帳戶摘要已更新，尚無網關事件"
    return check.result(normal, login=login, send_state=state, send_label=label,
                        gate_reasons=list(dict.fromkeys(reasons)), positions=held, pending_orders=orders,
                        alerts=alerts, reported_at=at, last_event_at=event_at)


def state_overview(data_dir, *, now=None, configured_hosts=(), summary_every_s=60):
    """Build a JSON-compatible report from one data root. No global paths or services."""
    root = Path(data_dir).absolute()
    now = datetime.now(timezone.utc) if now is None else now
    if now.tzinfo is None:
        raise ValueError("檢查時間必須帶時區")
    now = now.astimezone(timezone.utc)
    coverage = _Check(root)
    hosts = {name for name in configured_hosts if isinstance(name, str) and HOST.fullmatch(name)}
    hosts.update(coverage.directories(root / "edge") | coverage.directories(root / "packages"))
    owners = {}
    for name, entry in coverage.object(root / "shadow" / "_edge.json", "工作站影子登記").items():
        if (not PIPELINE.fullmatch(name) or not isinstance(entry, dict) or
                not isinstance(entry.get("host"), str) or not HOST.fullmatch(entry["host"]) or
                entry.get("phase") not in ("edge", "parallel", "handover")):
            coverage.flag("error", "工作站影子登記格式有誤")
            continue
        owners[name] = entry
        hosts.add(entry["host"])
    assignments = coverage.object(root / "shadow" / "_assignments.json", "影子計算工作站登記")
    for name, worker in assignments.items():
        if not PIPELINE.fullmatch(name) or not isinstance(worker, str) or not HOST.fullmatch(worker):
            coverage.flag("error", "影子計算工作站登記格式有誤")
            continue
        owners.setdefault(name, {"host": worker})
    try:
        for name in pipeline_ids(root / "shadow"):
            owners.setdefault(name, {"host": "local"})
    except LedgerReadError:
        coverage.flag("error", "影子帳本目錄無法讀取")
    workstations = []
    for host in sorted(hosts | {owner["host"] for owner in owners.values()}):
        base = root / "edge" / host
        edge = host in hosts
        row = {"id": host}
        options = configured_hosts.get(host) if isinstance(configured_hosts, dict) else None
        market_only = host == "windows-mt4" and isinstance(options, dict) and options.get("market_only") is True
        pull = _pull(root, base, now, market_only=market_only) if edge else None
        if edge:
            row["pull"] = pull
        pipes = {name: owner for name, owner in owners.items() if owner["host"] == host}
        # 純行情沒有預期的交易或影子回報。若真的有登記或留存記錄，仍照常核查。
        if not market_only or pipes or (base / "shadow_apply.json").exists() or (base / "shadow_alarm.json").exists():
            row["shadow"] = _shadow(root, base, pipes, pull["cursor_seq"] if edge else None, now, edge)
        if edge and (not market_only or (root / "packages" / host).exists() or (base / "packages").exists()):
            row["packages"] = _packages(root, base, host)
        if edge and (not market_only or (base / "gateway").exists()):
            row["gateway"] = _gateway(root, base, now, max(1, int(summary_every_s)) * 3)
        worst = max((v for v in row.values() if isinstance(v, dict)), key=lambda v: SEVERITY[v["status"]])
        row.update(status=worst["status"], reason=worst["reason"])
        workstations.append(row)
    if not workstations:
        coverage.flag("lagging", "尚無工作站或影子帳本資料")
    discovery_note = coverage.reason
    for row in workstations:
        coverage.flag(row["status"], f"{row['id']}，{row['reason']}")
    return coverage.result("各工作站回報一致", checked_at=_iso(now), discovery_note=discovery_note,
                           workstations=workstations)


def configured_overview(data_dir):
    from ..data import config
    edge = config.settings().get("edge") or {}
    hosts = (edge.get("pull") or {}).get("hosts") or {}
    every = (edge.get("gateway") or {}).get("summary_every_s") or 60
    return state_overview(data_dir, configured_hosts=hosts, summary_every_s=every)


def details(section, report):
    """Display the same operator-facing measurements in the terminal and console."""
    def text(value):
        return "—" if value is None else str(value)

    if section == "pull":
        assisted = [("接收器", "由主控代啟，離線接收需開啟工作站的 FxExec")] if report.get("assisted") else []
        return assisted + [("已拉取／工作站最新", f"{text(report['cursor_seq'])}／{text(report['remote_last_seq'])}"),
                ("落後筆數", text(report["lag"])), ("最後聯絡", text(report["last_contact"])),
                ("最近錯誤", report["last_error"] or "—"),
                ("拉取告警", {True: "有", False: "無", None: "無法讀取"}[report["alarm"]])]
    if section == "shadow":
        pairs = []
        if report["applied_seq"] is not None or report["cursor_seq"] is not None:
            pairs = [("已併帳／已拉取", f"{text(report['applied_seq'])}／{text(report['cursor_seq'])}"),
                     ("待核對筆數", text(report["lag"])), ("待收齊組數", text(report["pending_group_count"]))]
            if report["pending_groups"]:
                pairs.append(("待收齊的管道", "、".join(report["pending_groups"])))
        for p in report["pipelines"]:
            source = "本機正式帳本" if p["phase"] == "parallel" else "最新行情"
            value = f"{source} {text(p['latest_bar'])}"
            if p["phase"] == "parallel":
                value += f" · 工作站對照帳本 {text(p['parallel_bar'])}"
            pairs.append((p["id"], f"{value} · {STATUS_LABELS[p['status']]} · {p['reason']}"))
        return pairs
    if section == "packages":
        return [("總台預期／工作站生效",
                 f"{text(report['expected_version'])}／{text(report['active_version'])}"),
                ("最近推送", text(report["pushed_version"])), ("待生效", text(report["staged_version"])),
                ("最後更新", text(report["updated_at"]))]
    return [("帳號", text(report["login"])), ("送單狀態", text(report["send_label"])),
            ("閘門原因", "、".join(report["gate_reasons"]) or "—"),
            ("持倉／掛單", f"{text(report['positions'])}／{text(report['pending_orders'])}"),
            ("最後回報", text(report["reported_at"])), ("最後事件", text(report["last_event_at"])),
            ("最近告警", "、".join(f"{text(a['at'])} {a['message']}" for a in report["alerts"]) or "—")]


SECTION_LABELS = {"pull": "行情與帳本回傳", "shadow": "影子帳本", "packages": "策略包", "gateway": "下單網關"}


def format_report(report):
    lines = [f"狀態總覽（UTC）  {report['checked_at']}  {STATUS_LABELS[report['status']]}"]
    if report["discovery_note"]:
        lines.append(report["discovery_note"])
    for host in report["workstations"]:
        lines.append(f"\n{host['id']}  {STATUS_LABELS[host['status']]}")
        for key, label in SECTION_LABELS.items():
            if key in host:
                part = host[key]
                lines.append(f"  {label}  {STATUS_LABELS[part['status']]}  {part['reason']}")
                lines.extend(f"    {name}  {value}" for name, value in details(key, part))
    return "\n".join(lines)


def add_args(parser):
    sub = parser.add_subparsers(dest="diag_action", required=True)
    state = sub.add_parser("state", help="查看各工作站的回傳、影子帳本、策略包與網關")
    state.add_argument("--data-dir", type=Path, help="Mac 資料目錄")
    state.add_argument("--json", action="store_true", help="輸出 JSON")
    state.set_defaults(func=command)


def command(args: argparse.Namespace):
    from ..data import config
    result = configured_overview(args.data_dir if args.data_dir is not None else config.data_dir())
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else format_report(result))
