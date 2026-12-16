"""`fx edge drill-status`：E4 驗收演練的唯讀觀測（總台經 SSH 跑，scripts/p5_edge_acceptance.py 用）。

只讀，不寫任何檔、不碰執行器：
- 執行器狀態檔（state/edge_status.json）：pid、started_at、now（判斷執行器在不在跑、有沒有重啟過）；
- 包管理器 packages/state.json：生效版本、待生效、演練管道的閘門狀態／退役／最近受理的演練控制單、最近事件；
- 網關 gateway/current.json 與 gateway/<帳號>/：account.json、status.json（帳戶類型、送單閘門、對賬、就緒、
  各演練策略的 leg、退役 leg、在途指令、報價）；
- 網關帳本 journal.sqlite（SQLite 唯讀 URI）：最近一份快照裡演練 magic 的票據（止損止盈）、其他系統票據數，
  演練策略在 after_id 之後的事件（指令、成交、leg 變化、平倉、風控決定），演練策略的開倉／掛單指令總數；
- --replay：用帳本記下的輸入重算全部風控決定（fx.live.risk_gate.replay_decisions，唯讀）。

輸出一行純 ASCII 的 JSON。不含令牌、不含私鑰。Windows：不 import fcntl。
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

PIPE_RE = re.compile(r"drill-[a-z0-9_-]{1,42}")
EVENT_KINDS = ("command", "fill", "leg_map", "leg_update", "leg_gone", "trade_closed", "result", "risk_decision",
               "freeze", "unfreeze", "cancel", "lost", "unknown")
MAX_EVENTS = 400


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)


def _slim(kind: str, data: dict) -> dict:
    if kind == "risk_decision":
        dec = data.get("decision") or {}
        act = (data.get("inputs") or {}).get("action") or {}
        return {"accepted": dec.get("accepted"), "reasons": dec.get("reasons"), "lots": dec.get("lots"),
                "live": data.get("live"), "action": act.get("action"), "leg_id": act.get("leg_id")}
    return data


def collect(root: Path, pipelines, *, after_id: int = 0, replay: bool = False) -> dict:
    root = Path(root)
    pipes = [p for p in pipelines if PIPE_RE.fullmatch(p)]
    ex = _read_json(root / "state" / "edge_status.json")
    out = {"v": 1, "executor": {k: ex.get(k) for k in ("pid", "started_at", "now", "code_sha")},
           "gateway_enabled": "gateway" in ex,
           "gateway_summary": {k: (ex.get("gateway") or {}).get(k) for k in ("send_enabled", "current", "error")}}
    # 先看收件匣再讀原子狀態。包管理器先記錄結果、再移走 .ready。
    try:
        (root / "run" / "hold").stat()
        out["held"] = True
    except FileNotFoundError:
        out["held"] = False
    except OSError:
        out["held"] = None
    try:
        ready = sorted(f.stem for f in (root / "packages" / "inbox").iterdir()
                       if f.suffix == ".ready" and (re.fullmatch(r"pkg-\d+", f.stem)
                       or (f.stem.startswith("ctl-") and any(f.stem.endswith("-" + p) for p in pipes))))
    except FileNotFoundError:
        ready = []
    except OSError:
        ready = None
    st = _read_json(root / "packages" / "state.json")
    staged = st.get("staged") or None
    out["packages"] = {
        "inbox_ready": ready, "active_package_sha256": st.get("active_package_sha256"),
        "active_version": st.get("active_version"), "seen_max": max(st.get("seen_versions") or [0]),
        "staged": None if not staged else {"version": staged.get("version"),
                                           "package_sha256": staged.get("package_sha256"),
                                           "entries": {p: {"change": e.get("change"), "effective": e.get("effective"),
                                                           "effective_at": e.get("effective_at")}
                                                       for p, e in (staged.get("entries") or {}).items()}},
        "entry_state": {p: (st.get("entry_state") or {}).get(p) for p in pipes},
        "retiring": {p: (st.get("retiring") or {}).get(p) for p in pipes},
        "drill": {p: (st.get("drill") or {}).get(p) for p in pipes},
        "recent_events": (st.get("recent_events") or [])[-12:],
        "pipelines": sorted((st.get("entry_state") or {}).keys())}
    cur = _read_json(root / "gateway" / "current.json").get("login")
    out["login"] = cur
    if not isinstance(cur, int):
        return out
    gdir = root / "gateway" / str(cur)
    acc = _read_json(gdir / "account.json")
    gs = _read_json(gdir / "status.json")
    ea = gs.get("ea") or {}
    by_pipe = {s.get("pipeline"): (sid, s) for sid, s in (gs.get("strategies") or {}).items()}
    strategies, magics, sids = {}, {}, {}
    for p in pipes:
        sid, s = by_pipe.get(p, (None, None))
        if s is None:
            continue
        sids[sid] = p
        magics[s.get("magic")] = p
        strategies[p] = {k: s.get(k) for k in ("magic", "mode", "base_lots", "frozen", "target_seq", "target_status",
                                               "valid_until", "hold", "legs", "retired", "active_commands", "notes",
                                               "converged", "closing_all")}
        strategies[p]["strategy_id"] = sid
    out["gateway"] = {
        "account": {"login": cur, "server": acc.get("server"), "trade_mode": acc.get("trade_mode")},
        "updated_at": gs.get("updated_at"), "mode": gs.get("mode"), "send_enabled": gs.get("send_enabled"),
        "gate_reasons": gs.get("gate_reasons"), "broker_rules": gs.get("broker_rules"),
        "ea": {k: ea.get(k) for k in ("boot", "last_book_at", "age_s", "login", "trade_mode", "symbols", "orders")},
        "reconcile": gs.get("reconcile"), "ready": gs.get("ready"), "halt": gs.get("halt"),
        "strategies": strategies,
        "system_magics": sorted(s.get("magic") for s in (gs.get("strategies") or {}).values()
                                if s.get("mode") != "paper"),
        "other_active_commands": sum(len(s.get("active_commands") or []) for sid, s in
                                     (gs.get("strategies") or {}).items() if sid not in sids),
        "alerts": (gs.get("alerts") or [])[:8]}
    jpath = gdir / "journal.sqlite"
    if not jpath.exists():
        return out
    sysm = set(out["gateway"]["system_magics"])
    db = _ro(jpath)
    try:
        row = db.execute("SELECT id, at_utc, data FROM events WHERE kind='book' ORDER BY id DESC LIMIT 1").fetchone()
        if row is not None:
            b = json.loads(row[2])
            orders = b.get("orders") or []
            out["book"] = {"id": row[0], "at": row[1], "funds": b.get("funds"),
                           "drill_orders": [{k: o.get(k) for k in ("ticket", "sym", "type", "lots", "open_price", "sl",
                                                                   "tp", "magic", "comment")}
                                            for o in orders if o.get("magic") in magics],
                           "system_orders": sum(1 for o in orders if o.get("magic") in sysm and o.get("magic")
                                                not in magics),
                           "other_orders": sum(1 for o in orders if o.get("magic") not in sysm)}
        out["last_id"] = (db.execute("SELECT MAX(id) FROM events").fetchone() or [0])[0] or 0
        events = []
        if sids:
            marks = ",".join("?" * len(sids))
            kinds = ",".join("?" * len(EVENT_KINDS))
            rows = db.execute(f"SELECT id, at_utc, kind, strategy, cid, data FROM events WHERE id > ? AND "
                              f"strategy IN ({marks}) AND kind IN ({kinds}) ORDER BY id LIMIT {MAX_EVENTS}",
                              (int(after_id), *sids, *EVENT_KINDS)).fetchall()
            for i, at, k, s, c, d in rows:
                events.append({"id": i, "at": at, "kind": k, "pipeline": sids.get(s), "cid": c,
                               "data": _slim(k, json.loads(d))})
            counts = {}
            for s, d in db.execute(f"SELECT strategy, data FROM events WHERE kind='command' AND strategy IN ({marks})",
                                   tuple(sids)):
                act = json.loads(d).get("action")
                key = sids[s]
                counts.setdefault(key, {}).setdefault(act, 0)
                counts[key][act] += 1
            out["command_counts"] = counts
        out["events"] = events
    finally:
        db.close()
    if replay:
        from ..live.risk_gate import replay_decisions
        res = replay_decisions(jpath)
        out["replay"] = {"decisions": res["decisions"], "refused": res["refused"], "ok": res["ok"],
                         "mismatches": len(res["mismatches"]),
                         "mismatch_ids": [m["id"] for m in res["mismatches"]][:20]}
    return out


def main(root: Path, pipelines, *, after_id: int = 0, replay: bool = False) -> int:
    bad = [p for p in pipelines if not PIPE_RE.fullmatch(p)]
    if bad or not pipelines:
        print(json.dumps({"v": 1, "error": f"管道代號必須是 drill- 開頭：{bad or '（沒有給）'}"}))
        return 2
    # 純 ASCII（\u 轉義）：經 SSH／PowerShell 傳回不受主控台字碼頁影響
    print(json.dumps(collect(root, pipelines, after_id=after_id, replay=replay), ensure_ascii=True,
                     separators=(",", ":"), default=str))
    return 0


__all__ = ["collect", "main", "PIPE_RE"]
