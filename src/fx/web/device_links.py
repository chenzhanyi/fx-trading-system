"""行情連線只按工作站及終端實例判讀，不讓登入的券商帳號決定主機。"""
from __future__ import annotations

import json
from pathlib import Path

from ..bridge.httpd import RECEIVED_AT_MAX_AHEAD_S as CLOCK_SKEW_S
from ..bridge.livestore import source_id
from ..diag.edge_evidence import cursor_at, host_directory
from ..edge.outbox import SEG_RE, ChainBroken, check_record, decode_body, parse_iso
from .offnetwork import PROBE_FRESH_S


def simulated_source(sid: str, source: dict) -> bool:
    # 測試 EA 也可以掛在已登記的主機。
    return bool(source.get("simulated")) or any(
        str(value or "").lower().startswith("sim")
        for value in (sid, source.get("server"), source.get("company"), source.get("ea")))


def quote_source_key(settings: dict, sid: str, source: dict) -> str | None:
    """採集狀態和近期行情共用設備登記。舊終端換伺服器後仍按實例核對。"""
    cfg = settings.get("bridge") or {}
    mapping = cfg.get("source_workstations") or {}
    terminals = cfg.get("terminal_workstations") or {}
    pull = (settings.get("edge") or {}).get("pull") or {}
    hosts = set(mapping.values()) | set(terminals.values()) | set(pull.get("hosts") or {})
    key = sid.partition("-i-")[0]
    if key in hosts or key in mapping:
        return key
    if source.get("workstation") in hosts:
        return source["workstation"]
    instance, server = source.get("instance"), source.get("server")
    if instance and instance in terminals and server and sid == source_id(server, instance):
        return terminals[instance]
    return None


def _edge_terminals(directory: Path):
    """從已提交游標倒查近期心跳。只看有界的鏡像尾段，不啟動拉取或改游標。"""
    cursor = cursor_at(directory / "cursor.json")
    seq, digest = cursor["seq"], cursor["h"]
    folder = directory / "outbox"
    if folder.is_symlink() or (directory / "alarm.json").exists():
        return {}
    files = sorted(p for p in folder.glob("outbox-*.jsonl") if SEG_RE.fullmatch(p.name))
    result = {}
    for path in reversed(files[-2:]):
        if path.is_symlink():
            return {}
        with path.open("rb") as f:
            start = max(0, f.seek(0, 2) - 1024 * 1024)
            f.seek(start)
            if start:
                f.readline()
            data = f.read(1024 * 1024)
        for line in reversed(data.splitlines(keepends=True)):
            if not line.endswith(b"\n"):
                continue
            rec = json.loads(line)
            if rec["seq"] > cursor["seq"]:
                continue
            if (rec["seq"], rec["h"]) != (seq, digest):
                return {}
            check_record(rec)
            seq, digest = seq - 1, rec["prev"]
            if rec["kind"] != "heartbeat" or rec["path"] != "/bridge/v1/heartbeat":
                continue
            obj = json.loads(decode_body(rec))
            source = obj["source"]
            terminal = source.get("instance") or ""
            result.setdefault(terminal, {"source": source_id(source["server"], terminal),
                                         "at": rec["at"], "connected": obj["connected"],
                                         "ea": obj.get("ea"), "gmt": (obj.get("times") or {}).get("gmt")})
        if start:
            break
    return result


def _same_forwarded_heartbeat(mirror: dict, source: dict) -> bool:
    """工作站時鐘快時，pull 會以主控接收時間封頂。只合併兩端可交叉核對的同一筆回報。"""
    gmt, skew = mirror.get("gmt"), source.get("clock_skew_s")
    if (type(gmt) is not int or type(skew) is not int or not source.get("server")
            or not source.get("ea") or mirror.get("ea") != source["ea"]
            or mirror.get("connected") is not source.get("connected")
            or mirror["source"] != source_id(source["server"], source.get("instance"))
            or not source.get("symbols_reported_at")):
        return False
    reported = parse_iso(source["symbols_reported_at"])
    # Receiver 的 last_heartbeat 截到秒，clock_skew_s 由同一筆的 EA GMT 減接收時間取整。
    return (int(reported) == parse_iso(source["last_heartbeat"])
            and int(gmt - reported) == skew
            and abs(parse_iso(mirror["at"]) - gmt) <= CLOCK_SKEW_S)


def _relay_terminals(root, host):
    if not root:
        return {}
    path = host_directory(Path(root) / ".cache" / "bridge" / "devices", host) / "heartbeat.json"
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        return {}
    obj = json.loads(path.read_text())
    return obj["terminals"] if obj.get("host") == host else {}


def _recent_pull_time(value, now):
    """回傳時刻由主控記錄，不能用未來或過期的回報證明在線。"""
    try:
        at = parse_iso(value)
        return at if 0 <= now - at <= PROBE_FRESH_S else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _receiver(directory, host, now) -> tuple[str | None, bool]:
    """同一份快照分別提供接收器狀態和設備回傳證據。"""
    try:
        path = directory / "pull_status.json"
        if path.is_symlink():
            return None, False
        status = json.loads(path.read_text(encoding="utf-8"))
        if status.get("host") != host:
            return None, False
        state = status.get("state")
        updated = _recent_pull_time(status.get("updated_at"), now)
        contact = _recent_pull_time(status.get("last_contact"), now)
        recent = updated is not None and contact is not None and contact <= updated
        if state == "connected":
            market = status.get("market")
            if (market not in ("listening", "mt4_stopped", "receiver_stopped")
                    or _recent_pull_time(status.get("market_at"), now) is None):
                market = None
            return market, recent
        if updated is not None and state in ("backoff", "stopped", "alarm"):
            # 重試只會刷新 updated_at，不能讓舊的 last_contact 一直算作短暫中斷。
            return ("reconnecting" if state == "backoff" and recent else "link_down"), False
    except (ValueError, TypeError, OSError, AttributeError):
        pass
    return None, False


def _aggregate(states):
    states = set(states)
    if len(states) == 1:
        return states.pop()
    if "error" in states:
        return "partial"
    if "unknown" in states or not states:
        return "unknown"
    return "normal" if "normal" in states else "closed"


def _station(worker, now):
    try:
        if 0 <= now - parse_iso(worker.get("last_checked")) <= PROBE_FRESH_S:
            return {"ready": "normal", "paused": "normal", "ssh_online": "normal",
                    "incompatible": "normal", "offline": "error"}.get(worker.get("state"), "unknown")
    except (ValueError, TypeError, OverflowError):
        pass
    return "unknown"


def device_view(server, settings, edge, bridge, now, paused):
    cfg = settings.get("bridge") or {}
    mapping = cfg.get("source_workstations") or {}
    terminals = cfg.get("terminal_workstations") or {}
    pull_hosts = (((settings.get("edge") or {}).get("pull") or {}).get("hosts") or {})
    roster = (settings.get("shadow") or {}).get("workers") or {}
    research = getattr(server, "research", None)
    view = research.snapshot() if research else {}
    workers = {w["id"]: w for w in view.get("workers", []) if w.get("enabled") is not False} if view.get("available") else {}
    hosts = dict.fromkeys([*(h for h, r in roster.items() if r.get("enabled", True)),
                           *pull_hosts, *mapping.values(), *terminals.values(), *workers])
    raw = {s.get("id"): s for s in bridge.get("sources", [])}
    timeout = 3 * float(cfg.get("heartbeat_s") or 10)
    stamp = now.timestamp()
    devices = []
    for host in hosts:
        station = _station(workers.get(host, {}), stamp)
        row = {"id": host, "station": station, "feed": "unknown", "interfaces": []}
        devices.append(row)
        try:
            directory = host_directory(edge, host)
            if directory.is_symlink():
                continue
            if paused(edge, host, now):
                row["feed"] = "paused"
                continue
            receiver = None
            if host in pull_hosts:
                if (directory / "alarm.json").exists():
                    row["feed"] = "error"
                    continue
                receiver, connected = _receiver(directory, host, stamp)
                if connected:
                    row["pull_connected"] = True
                if receiver in ("mt4_stopped", "receiver_stopped", "link_down", "reconnecting"):
                    row["feed"] = receiver
                    continue
                current = _edge_terminals(directory) if (directory / "cursor.json").is_file() else {}
            else:
                current = _relay_terminals(getattr(server.console, "git_root", None), host)
            # 工作站來源直接依 workstation/sid 合併；舊版固定終端登記維持跨伺服器沿用，僅登記舊伺服器來源的設定只用於列出設備。
            for sid, src in raw.items():
                hb_at = src.get("last_heartbeat")
                if not hb_at:
                    continue
                instance = src.get("instance")
                is_ws_match = (src.get("workstation") == host or sid == host or sid.startswith(host + "-i-"))
                if is_ws_match:
                    terminal = instance or ""
                else:
                    if not instance or not src.get("server") or sid != source_id(src["server"], instance):
                        continue
                    if terminals.get(instance, mapping.get(sid)) != host:
                        continue
                    terminal = instance
                prev = current.get(terminal)
                if (not prev or parse_iso(prev["at"]) < parse_iso(hb_at)
                        or (is_ws_match and (parse_iso(prev["at"]) == parse_iso(hb_at)
                                             or _same_forwarded_heartbeat(prev, src)))):
                    current[terminal] = {"at": hb_at, "source": sid, "connected": src.get("connected")}
            for terminal, hb in current.items():
                age = stamp - parse_iso(hb["at"])
                state, reason = "unknown", "unverified"
                session = raw.get(hb["source"], {}).get("session_status")
                if age > timeout and session == "closed":
                    state, reason = "closed", "closed"
                elif age > timeout:
                    state, reason = "error", "expired"
                elif age >= -CLOCK_SKEW_S and type(hb["connected"]) is bool:
                    if station == "unknown":
                        row["station"] = "normal"
                    state, reason = ("normal", "online") if hb["connected"] else ("error", "broker_down")
                row["interfaces"].append({"source": hb["source"], "terminal": terminal,
                                          "state": state, "reason": reason})
            row["feed"] = _aggregate(i["state"] for i in row["interfaces"])
            if receiver == "listening" and not row["interfaces"]:
                row["feed"] = "waiting_ea"
        except (KeyError, TypeError, AttributeError, OSError, ValueError, OverflowError, ChainBroken):
            row.update(feed="unknown", interfaces=[])
    return {"devices": devices}
