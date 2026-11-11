"""python -m fx strategy freeze，以及回測時記錄的凍結狀態。

凍結.json：
  {"code": 代號, "current": 最近一次凍結, "history": [每次凍結，舊的在前]}
  每次凍結記：version、date、frozen_at、sheet_sha256（規則單指紋，見 sheet.normalized_text）、
  code_sha256（strategy.py 原始字節）、rule_ids（當時規則單上用過的全部編號）、verify_time。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .sheet import (CODE_NAME, SHEET_NAME, file_sha256, normalized_text, parse, set_status_and_freeze_log,
                    sheet_sha256)

FREEZE_NAME = "凍結.json"
VERIFY_NAME = "校驗記錄.json"


class FreezeRefused(Exception):
    pass


def read_freeze(code_dir: Path) -> dict | None:
    p = Path(code_dir) / FREEZE_NAME
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {"corrupt": True}


def read_verify(code_dir: Path) -> dict | None:
    p = Path(code_dir) / VERIFY_NAME
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return None


def current_hashes(code_dir: Path) -> tuple[str | None, str | None]:
    code_dir = Path(code_dir)
    s = code_dir / SHEET_NAME
    c = code_dir / CODE_NAME
    return (sheet_sha256(s) if s.is_file() else None, file_sha256(c) if c.is_file() else None)


def freeze_status(code_dir: Path) -> dict:
    """回測時寫進 params.json 的凍結狀態。status：frozen / unfrozen / mismatch。"""
    sh, cs = current_hashes(code_dir)
    fz = read_freeze(code_dir)
    cur = (fz or {}).get("current")
    out = {"sheet_sha256": sh, "code_sha256": cs}
    if not cur:
        return {"status": "unfrozen", "label": "未凍結", "version": None, **out}
    v = cur.get("version")
    if cur.get("sheet_sha256") == sh and cur.get("code_sha256") == cs:
        return {"status": "frozen", "label": f"已凍結 v{v}", "version": v, **out}
    return {"status": "mismatch", "label": f"與凍結版本 v{v} 不一致", "version": v, **out}


def freeze(code_dir: Path, *, lint_report=None, today: str | None = None) -> dict:
    """條件都滿足就寫凍結.json 並更新規則單的狀態與凍結記錄；否則拋 FreezeRefused（列出全部原因）。"""
    from .lint import lint

    code_dir = Path(code_dir)
    rep = lint_report or lint(code_dir)
    reasons = []
    if rep.errors:
        reasons.append(f"lint 有 {len(rep.errors)} 個錯誤，先運行 python -m fx strategy lint {code_dir.name} 改掉")
    if rep.open_questions:
        reasons.append("未決問題還沒清空：" + "、".join(rep.open_questions))
    if not rep.has_code:
        reasons.append("還沒有 strategy.py")
    sh, cs = rep.sheet_sha256, rep.code_sha256
    vr = read_verify(code_dir)
    if vr is None:
        reasons.append(f"沒有校驗記錄，先運行 python -m fx strategy verify {code_dir.name}")
    else:
        if vr.get("sheet_sha256") != sh or vr.get("code_sha256") != cs:
            reasons.append("校驗記錄對應的不是當前的規則單和 strategy.py（之後改過），請重新 verify")
        if not vr.get("passed"):
            bad = [c["name"] for c in vr.get("checks", []) if not c.get("passed")]
            reasons.append("校驗記錄沒有全部通過" + (f"：{'、'.join(bad)}" if bad else ""))
    fz = read_freeze(code_dir) or {}
    if fz.get("corrupt"):
        reasons.append(f"{FREEZE_NAME} 讀不出來，請人工檢查")
        fz = {}
    cur = fz.get("current")
    if cur and cur.get("sheet_sha256") == sh and cur.get("code_sha256") == cs:
        reasons.append(f"已經凍結為 v{cur.get('version')}，文件沒有改動，不需要重複凍結")
    elif cur and rep.version is not None and rep.version <= int(cur.get("version") or 0):
        reasons.append(f"已凍結過 v{cur.get('version')}；改動後要先把版本號加一")
    if reasons:
        raise FreezeRefused(reasons)

    sheet = parse(code_dir / SHEET_NAME)
    now = datetime.now(timezone.utc)
    rec = {"version": rep.version, "date": today or now.date().isoformat(),
           "frozen_at": now.isoformat(timespec="seconds"), "sheet_sha256": sh, "code_sha256": cs,
           "rule_ids": sorted({r.id for r in sheet.rules} | {q.id for q in sheet.questions}
                              | {r.key for r in sheet.rulings}),
           "verify_time": vr.get("time")}
    hist = list(fz.get("history", [])) + [rec]
    out = {"code": code_dir.name, "current": rec, "history": hist}
    log = [f"- v{h['version']}（{h['date']}）凍結。規則單指紋 `{h['sheet_sha256'][:16]}…`，"
           f"strategy.py 指紋 `{h['code_sha256'][:16]}…`，完整值見 {FREEZE_NAME}。" for h in hist]
    p = code_dir / SHEET_NAME
    new_text = set_status_and_freeze_log(p.read_text(encoding="utf-8"), "已凍結", log)
    if hashlib.sha256(normalized_text(new_text).encode("utf-8")).hexdigest() != sh:
        raise RuntimeError("內部錯誤：寫凍結記錄會改變規則單指紋，未寫入任何文件")
    (code_dir / FREEZE_NAME).write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    p.write_text(new_text, encoding="utf-8")
    return rec
