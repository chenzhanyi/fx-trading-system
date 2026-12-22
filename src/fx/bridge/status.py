"""讀接收端的狀態文件，算出給人看的連接狀態（控制台和 `python -m fx bridge status` 共用）。

狀態文件由接收端每幾秒寫一次；文件超過 RUNNING_FRESH_S 秒沒更新就當接收端沒在跑。
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from ..data.quality import open_mask
from .collection import reported_symbol_rows
from .httpd import RECEIVED_AT_MAX_AHEAD_S
from .livestore import source_id

RUNNING_FRESH_S = 20
START_CMD = "python -m fx bridge"
WS_LABELS = {"windows-office": "辦公室工作站", "windows-mt4": "家用工作站"}


def _workstation_of_entry(sid: str, s: dict, known_ws: set[str]) -> str | None:
    ws = s.get("workstation")
    if isinstance(ws, str) and ws:
        return ws
    if sid in known_ws:
        return sid
    for candidate in sorted(known_ws, key=len, reverse=True):
        if sid.startswith(candidate + "-i-"):
            return candidate
    return None


def _matches_terminal_id(sid: str, name: str | None, instance: str | None) -> bool:
    if not isinstance(name, str) or not name:
        return False
    if instance is not None and (not isinstance(instance, str) or not instance):
        return False
    return sid == source_id(name, instance)


def _ts(x) -> float | None:
    if not x:
        return None
    try:
        return datetime.fromisoformat(str(x)).timestamp()
    except ValueError:
        return None


def market_open(session: dict | None, now: float) -> bool:
    if not session:
        return True
    return bool(open_mask(pd.DatetimeIndex([pd.Timestamp(now, unit="s", tz="UTC")]), session)[0])


def session_status(session: dict | None, now: float) -> str:
    """Return the configured market schedule independently of EA connectivity."""
    if not session:
        return "unknown"
    return "open" if market_open(session, now) else "closed"


def load_view(state_path: Path, symbols: dict, now: float | None = None, *,
              source_workstations: dict | None = None) -> dict:
    now = time.time() if now is None else now
    p = Path(state_path)
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = None
    if not isinstance(st, dict):
        return {"exists": False, "running": False, "level": "off", "sources": [], "attention": [],
                "start_cmd": START_CMD, "now": now}
    upd = _ts(st.get("updated_at"))
    running = bool(st.get("running")) and upd is not None and now - upd <= RUNNING_FRESH_S
    cfg = {**(st.get("config") or {}), "received_at_max_ahead_s": RECEIVED_AT_MAX_AHEAD_S}
    symbol_map = cfg.get("symbol_map") if cfg.get("symbols_rev") and isinstance(cfg.get("symbol_map"), dict) else None
    stale_after = float(cfg.get("stale_after_s") or 30)
    skew_warn = float(cfg.get("clock_skew_warn_s") or 120)
    max_delay = float(cfg.get("live_max_delay_s") or 180)
    raw_sources = st.get("sources") or {}
    known_ws = set((source_workstations or {}).values()) | set(WS_LABELS)
    active_terminals: set[tuple[str, str | None]] = set()
    entries = []
    for sid, raw in sorted(raw_sources.items()):
        s = raw if isinstance(raw, dict) else {}
        seen = _ts(s.get("last_seen"))
        age = None if seen is None else now - seen
        online = running and age is not None and age <= stale_after
        ws = _workstation_of_entry(sid, s, known_ws)
        instance = s.get("instance")
        if online and age >= -RECEIVED_AT_MAX_AHEAD_S and ws and _matches_terminal_id(sid, ws, instance):
            active_terminals.add((ws, instance))
        entries.append((sid, s, ws, age, online))
    sources, att = [], []
    # 斷線時保留舊來源的診斷證據。相同設備和終端已有逾時紀錄時，首頁只報一次。
    overdue_terminals = {(ws, s.get("instance")) for sid, s, ws, age, online in entries
                         if ws and _matches_terminal_id(sid, ws, s.get("instance"))
                         and age is not None and stale_after < age < 7 * 86400}

    def add(level, text, detail=""):
        att.append({"level": level, "text": text, "detail": detail, "href": "#/live"})
    for sid, s, ws, age, online in entries:
        server, instance = s.get("server"), s.get("instance")
        mapped_ws = None
        if (not ws and age is not None and age > stale_after
                and _matches_terminal_id(sid, server, instance)):
            if source_workstations is None:
                from ..web.live_mounts import source_workstations as configured_workstations
                source_workstations = configured_workstations()
            # 舊目錄用 server/instance 命名，登記到同一工作站且同一終端的新連線才可接替。
            mapped_ws = source_workstations.get(sid, source_workstations.get(source_id(server)))
            if (mapped_ws, instance) in active_terminals:
                continue
        display_ws = ws or mapped_ws
        display_name = WS_LABELS.get(display_ws, display_ws) or server or sid
        if instance:
            display_name = f"{display_name}／{instance}"
        state = ("broker_down" if s.get("connected") is False else "online") if online else ("offline" if running else "stopped")
        label = {"online": "EA 在線", "broker_down": "EA 在線，但 MT4 沒連上券商", "offline": "EA 心跳逾時",
                 "stopped": "接收端未啟動（下面是上次的狀態）"}[state]
        skew = s.get("clock_skew_s")
        syms = []
        # 早期只以券商命名、只送 bars 的客戶端可檢視已收 K 線，另標示尚無完整回報。
        bars_only = not ws and s.get("last_accepted_bars") and not (s.get("last_hello") or s.get("last_heartbeat"))
        legacy = "reported_symbols" not in s and (symbol_map is None or bool(bars_only))
        rows = reported_symbol_rows(s, None if legacy else symbol_map)
        for name, ss in sorted(rows.items()):
            if legacy and symbol_map is not None and symbol_map.get(ss.get("broker_symbol")) != name:
                continue
            last = _ts(ss.get("last_bar"))
            delay = None if last is None else now - (last + 60)
            sess = session_status((symbols.get(name) or {}).get("session"), now)
            mopen = sess != "closed"
            lvl = "idle"
            note = ""
            if sess == "closed":
                note = "休市"
            elif online:
                if delay is not None and delay > max(300, max_delay):
                    lvl, note = "warn", "沒有新 K 線"
                else:
                    lvl = "ok"
            today = ss.get("today") or {}
            syms.append({**{k: v for k, v in ss.items() if k not in ("recent_spreads", "gaps", "asked_at", "source_empty")},
                         "symbol": name, "level": lvl, "note": note, "delay_now_s": delay, "market_open": mopen,
                         "session_status": sess,
                         "today": today})
            if running and ss.get("digits_mismatch"):
                add("info", f"{name} 的小數位數與設置不一致",
                    f"EA 報 {ss.get('digits_ea')} 位，品種設置是 {ss.get('digits_cfg')} 位；照收，實時價格按 EA 的位數")
            if running and (ss.get("counts") or {}).get("uncertain"):
                add("warn", f"{name} 有 {ss['counts']['uncertain']} 根補發根時間不確定",
                    "跨越了券商時差變化，沒有寫進正式數據；見實時數據頁")
            hc = ss.get("history_check") or {}
            if running and hc.get("suspect_shift"):
                add("fault", f"{name} 的時間可能錯了 {hc.get('best_shift_min')} 分鐘",
                    "與歷史檔案同一時刻對照，錯開後反而更接近")
            if running and online and today.get("gap_open"):
                add("info", f"{name} 今天有 {today['gap_open']} 處缺口等 EA 補發",
                    f"共 {today.get('gap_open_minutes')} 分鐘")
        streak = int(s.get("bars_reject_streak") or 0)
        if running and streak >= 3:
            last = s.get("last_bars_reject") or {}
            add("warn", f"行情包連續被拒收 {streak} 次：{display_name}",
                f"EA 心跳正常但 K 線沒寫入；最後原因：{last.get('reason') or '未知'}")
        source_session = ("open" if any(x["session_status"] == "open" for x in syms)
                          else "closed" if syms and all(x["session_status"] == "closed" for x in syms)
                          else "unknown")
        if (running and state == "offline" and age is not None and age < 7 * 86400
                and (mapped_ws, instance) not in overdue_terminals):
            ago = f"{int(age)} 秒" if age < 120 else (f"{int(age // 60)} 分鐘" if age < 7200 else f"{age / 3600:.1f} 小時")
            if source_session == "closed":
                add("info", f"休市期間的 EA 心跳逾時：{display_name}",
                    f"最後一次聯繫在 {ago}前")
            else:
                add("warn", f"EA 心跳逾時：{display_name}", f"最後一次聯繫在 {ago}前")
        elif running and state == "broker_down":
            if source_session == "closed":
                add("info", f"券商連線狀態：{display_name}",
                    "目前所有已配置品種都在排定休市時段；EA 仍有聯繫，但 MT4 報告未連上券商")
            else:
                add("warn", f"MT4 沒連上券商：{display_name}", "EA 在線，但終端報告與券商斷開")
        if running and online and skew is not None and abs(skew) > skew_warn:
            add("info", f"EA 電腦時鐘與本機差 {int(skew)} 秒", "K 線時間按券商時差換算，不受影響；延遲數字會偏")
        off = s.get("offset") or {}
        sources.append({"id": sid, "workstation": s.get("workstation") or ws,
                        "display_workstation": display_ws,
                        "server": s.get("server"), "company": s.get("company"),
                        "instance": s.get("instance"), "ea": s.get("ea"),
                        "server_switches": s.get("server_switches") or [],
                        "state": state, "state_label": label, "online": online, "age_s": age,
                        "last_heartbeat": s.get("last_heartbeat"), "last_hello": s.get("last_hello"),
                        "symbols_reported_at": s.get("symbols_reported_at"),
                        "symbols_legacy": legacy,
                        "first_seen": s.get("first_seen"), "connected": s.get("connected"),
                        "queue": s.get("queue"), "dropped": s.get("dropped"), "clock_skew_s": skew,
                        "session_status": source_session,
                        "pc_tz_s": s.get("pc_tz_s"),
                        "offset": {"current": off.get("current"), "label": off.get("current_label"),
                                   "segments": off.get("segments") or [], "changes": off.get("changes") or [],
                                   "pending": off.get("pending"), "packet_last": off.get("packet_last")},
                        "rejects": s.get("rejects") or {"count": 0, "recent": []}, "symbols": syms})
    unmapped = st.get("unmapped") or {}
    if running and unmapped:
        add("warn", f"EA 發來未映射的品種：{'、'.join(sorted(unmapped))}", "在 config/settings.yaml 的 bridge.symbol_map 加上")
    if not running:
        level = "off"
    elif not sources:
        level = "wait"
    elif any(x["session_status"] != "closed" and x["state"] != "online" for x in sources):
        level = "warn"
    elif all(x["session_status"] == "closed" for x in sources):
        level = "closed"
    else:
        level = "ok"
    order = {"fault": 0, "warn": 1, "info": 2}
    return {"exists": True, "running": running, "level": level, "updated_at": st.get("updated_at"),
            "started_at": st.get("started_at"), "stopped_at": st.get("stopped_at"), "listen": st.get("listen"),
            "pid": st.get("pid"), "config": cfg, "rejects": st.get("rejects") or {"count": 0, "recent": []},
            "unmapped": unmapped, "sources": sources, "attention": sorted(att, key=lambda a: order[a["level"]]),
            "start_cmd": START_CMD, "now": now}


def render_text(v: dict) -> str:
    """`python -m fx bridge status` 的輸出。"""
    if not v["exists"]:
        return f"接收端沒有運行過（找不到狀態文件）。啟動：{START_CMD}"
    out = [("接收端運行中：" + str(v.get("listen"))) if v["running"]
           else f"接收端未啟動（上次狀態 {v.get('updated_at')}）。啟動：{START_CMD}"]
    rj = v["rejects"]
    out.append(f"拒收累計 {rj.get('count', 0)} 包" + (f"；最近一次：{rj['recent'][0]['reason']}" if rj.get("recent") else ""))
    for s in v["sources"]:
        out.append(f"\n來源 {s['id']}（{s.get('server')} / {s.get('company')}，EA {s.get('ea')}）：{s['state_label']}")
        age = s.get("age_s")
        out.append(f"  最後聯繫：{'—' if age is None else f'{int(age)} 秒前'}；券商時差 {s['offset'].get('label') or '未知'}；"
                   f"EA 時鐘偏差 {s.get('clock_skew_s')} 秒；排隊 {s.get('queue')}，溢出丟棄 {s.get('dropped')}")
        for c in s["offset"].get("changes") or []:
            out.append(f"  時差變化：{c['at']} 起 {c['label']}")
        for x in s["symbols"]:
            t = x.get("today") or {}
            d = x.get("delay_now_s")
            out.append(f"  {x['symbol']}（券商名 {x.get('broker_symbol')}）：最後一根 {x.get('last_bar')}，"
                       f"距今 {'—' if d is None else f'{int(d)} 秒'}{('，' + x['note']) if x.get('note') else ''}")
            out.append(f"    今日 {t.get('bars', 0)} 根（實時 {t.get('live', 0)}，補發 {t.get('backfill', 0)}）；"
                       f"缺口待補 {t.get('gap_open', 0)} 處 {t.get('gap_open_minutes', 0)} 分鐘，"
                       f"MT4 本身沒有的 {t.get('gap_source_empty_minutes', 0)} 分鐘；"
                       f"收盤點差中位 {t.get('spread_close_median')}、最大 {t.get('spread_close_max')}（point）")
            c = x.get("counts") or {}
            out.append(f"    累計：實時 {c.get('live', 0)}，補發 {c.get('backfill', 0)}，遲到 {c.get('late', 0)}，"
                       f"時間不確定 {c.get('uncertain', 0)}，覆蓋 {c.get('replaced', 0)}，忽略 {c.get('ignored', 0)}"
                       + ("；小數位與設置不一致" if x.get("digits_mismatch") else ""))
    for a in v["attention"]:
        out.append(f"! {a['text']}：{a['detail']}")
    return "\n".join(out)
