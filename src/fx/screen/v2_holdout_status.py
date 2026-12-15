"""第二輪保留段驗證的結論（只讀）：某策略的某個凍結版本，是否已在它的家族裡通過第二輪。

權威記錄是 ``screen_v2`` 設定的兩份檔（``v2_second_round._execute_family`` 寫的）：
- 家族帳本（``family_ledger``，SQLite）的 ``holdout_reservations``：每個家族只有一筆保留段預約，綁定一個
  version_id（＝``代號:v版本``）。保留段被回測守衛讀過 ⟹ ``consumed``；任何失敗 ⟹ ``failed_closed``；
  暫時失敗且保留段沒讀過 ⟹ 預約被刪掉、記進 ``holdout_releases``（可重試）。
- 第二輪審計記錄（``second_round_audit``，JSONL）：同一個 reservation_id 的終局事件 ``complete``（帶
  ``holdout.passed: true``）或 ``failed_closed``。

通過＝帳本裡**這個代號的這個版本**持有家族的保留段預約、狀態 ``consumed``，且審計記錄裡同一 reservation_id
的最後一個終局事件是 ``complete``、``holdout.passed`` 為 true、品種／家族／版本與帳本一致。帳本與審計對不上、
檔案讀不出來，一律算不通過（fail-closed）。家族的保留段被同家族別的版本用掉，也不算這個版本通過。

本模組不建檔、不改檔：帳本用 SQLite 唯讀模式開，不存在就是「尚未進行第二輪」。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from ..data import config as data_config


def configured_paths(settings: dict | None = None) -> tuple[Path | None, Path | None]:
    settings = data_config.settings() if settings is None else settings
    section = settings.get("screen_v2") or {}
    out = []
    for key in ("family_ledger", "second_round_audit"):
        value = section.get(key) if isinstance(section, dict) else None
        if not isinstance(value, str) or not value.strip():
            out.append(None)
            continue
        path = Path(value)
        out.append(path if path.is_absolute() else data_config.ROOT / path)
    return out[0], out[1]


def _verdict(passed: bool, state: str, detail: str, **extra) -> dict:
    return {"passed": passed, "state": state, "detail": detail, **extra}


def _terminal_event(audit_path: Path | None, reservation_id: str) -> dict | None:
    if audit_path is None or not audit_path.is_file():
        return None
    latest = None
    with audit_path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if (isinstance(row, dict) and row.get("reservation_id") == reservation_id
                    and row.get("event") in ("complete", "failed_closed")):
                latest = row
    return latest


def second_round_verdict(code: str, version, *, settings: dict | None = None) -> dict:
    """``{"passed", "state", "detail", ...}``；state 取值：none／other_version／reserved／failed／passed／
    mismatch／unreadable。只有 state == "passed" 時 passed 為 True。"""
    if not isinstance(code, str) or not code or isinstance(version, bool) or not isinstance(version, int):
        return _verdict(False, "none", "沒有凍結版本，未進行第二輪保留段驗證")
    version_id = f"{code}:v{version}"
    try:
        ledger_path, audit_path = configured_paths(settings)
        if ledger_path is None or not ledger_path.is_file():
            return _verdict(False, "none", "尚未進行第二輪保留段驗證")
        uri = ledger_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            families = db.execute("SELECT symbol, family_id FROM versions WHERE version_id=? AND strategy_code=?",
                                  (version_id, code)).fetchall()
            holdouts = [db.execute("SELECT * FROM holdout_reservations WHERE symbol=? AND family_id=?",
                                   (f["symbol"], f["family_id"])).fetchone() for f in families]
    except (OSError, sqlite3.Error) as exc:
        return _verdict(False, "unreadable", f"第二輪記錄讀不出來：{type(exc).__name__}")
    holdouts = [dict(h) for h in holdouts if h is not None]
    mine = [h for h in holdouts if h["version_id"] == version_id]
    if not mine:
        if holdouts:
            other = holdouts[0]["version_id"]
            return _verdict(False, "other_version", f"家族的保留段已由 {other} 使用，這個版本沒有第二輪結論")
        return _verdict(False, "none", "尚未進行第二輪保留段驗證")
    best = None
    for h in mine:
        ident = {"symbol": h["symbol"], "family_id": h["family_id"], "reservation_id": h["reservation_id"]}
        if h["status"] == "reserved":
            best = best or _verdict(False, "reserved", "第二輪保留段驗證進行中", **ident)
            continue
        if h["status"] == "failed_closed":
            best = _verdict(False, "failed", "第二輪保留段驗證未通過", **ident)
            continue
        if h["status"] != "consumed":
            best = best or _verdict(False, "mismatch", f"第二輪記錄狀態不明（{h['status']}）", **ident)
            continue
        try:
            event = _terminal_event(audit_path, h["reservation_id"])
        except (OSError, UnicodeDecodeError) as exc:
            return _verdict(False, "unreadable", f"第二輪審計記錄讀不出來：{type(exc).__name__}", **ident)
        holdout = (event or {}).get("holdout") if isinstance(event, dict) else None
        if (event is not None and event.get("event") == "complete" and isinstance(holdout, dict)
                and holdout.get("passed") is True
                and (event.get("symbol"), event.get("family_id"), event.get("version_id"))
                == (h["symbol"], h["family_id"], version_id)):
            return _verdict(True, "passed", "第二輪保留段驗證通過", completed_at=event.get("completed_at"),
                            n_trades=holdout.get("n_trades"), expectancy_pips=holdout.get("expectancy_pips"),
                            **ident)
        if event is not None and event.get("event") == "failed_closed":
            best = _verdict(False, "failed", "第二輪保留段驗證未通過", **ident)
        else:
            best = best or _verdict(False, "mismatch", "第二輪帳本與審計記錄對不上，不算通過", **ident)
    return best
