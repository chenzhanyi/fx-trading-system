"""python -m fx strategy freeze，以及回測時記錄的凍結狀態。

凍結.json：
  {"code": 代號, "current": 最近一次凍結, "history": [每次凍結，舊的在前]}
  每次凍結記：version、date、frozen_at、sheet_sha256（規則單指紋，見 sheet.normalized_text）、
  code_sha256（strategy.py 原始字節）、rule_ids（當時規則單上用過的全部編號）、verify_time。
  可選 deps_confirmed：凍結之後系統代碼改過、verify 在凍結時的區間上確認成交逐筆不變時記下
  {deps, verify_time, trades_sha256, changed}；之後「系統代碼改過」的比較以它為準。版本與凍結指紋不動。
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


# 凍結指紋只蓋規則單和 strategy.py。策略的成交還依賴下面這些系統代碼；凍結時記下它們的指紋，
# 並記下校驗區間上的成交指紋，之後「依賴變了」至少看得見（lint 警告、verify 對照成交）。
DEP_FILES = ["src/fx/indicators.py", "src/fx/backtest/strategy.py", "src/fx/backtest/engine.py",
             "src/fx/backtest/gate.py", "src/fx/backtest/costs.py", "src/fx/data/resample.py"]


def deps_sha256() -> dict:
    from ..data.config import ROOT
    files = {f: file_sha256(ROOT / f) for f in DEP_FILES}
    combined = hashlib.sha256("".join(f"{k}={v}\n" for k, v in files.items()).encode()).hexdigest()
    return {"files": files, "combined": combined}


def changed_deps(old: dict | None, new: dict | None = None) -> list[str]:
    """凍結時記的依賴指紋與現在相比，改過的文件；舊凍結記錄沒有這一項 ⟹ 空列表（無從比較）。"""
    if not old or "files" not in old:
        return []
    new = new or deps_sha256()
    return [f for f in sorted(set(old["files"]) | set(new["files"]))
            if old["files"].get(f) != new["files"].get(f)]


def effective_deps(cur: dict | None) -> dict | None:
    """「系統代碼改過沒有」的比較基準：最近一次確認過的指紋，沒有就用凍結時的。"""
    cur = cur or {}
    conf = cur.get("deps_confirmed") or {}
    return conf.get("deps") or cur.get("deps")


def confirm_deps(code_dir: Path, verify_record: dict, *, changed: list[str]) -> None:
    """verify 全部通過且成交與凍結時逐筆相同：把現在的系統代碼指紋記為已確認（只動 凍結.json 的這一項）。"""
    p = Path(code_dir) / FREEZE_NAME
    fz = json.loads(p.read_text(encoding="utf-8"))
    cur = fz["current"]
    if verify_record.get("trades_sha256") != cur.get("trades_sha256"):
        raise RuntimeError("內部錯誤：成交指紋與凍結時不同，不能確認系統代碼指紋")
    conf = {"deps": verify_record["deps"], "verify_time": verify_record["time"],
            "trades_sha256": verify_record["trades_sha256"], "changed": list(changed)}
    cur["deps_confirmed"] = conf
    hist = fz.get("history") or []
    if hist and hist[-1].get("version") == cur.get("version") and hist[-1].get("code_sha256") == cur.get("code_sha256"):
        hist[-1]["deps_confirmed"] = conf
    p.write_text(json.dumps(fz, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def same_range(a: dict | None, b: dict | None) -> bool:
    return bool(a and b) and a.get("start") == b.get("start") and a.get("end") == b.get("end")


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
        dc = changed_deps(effective_deps(cur))
        label = f"已凍結 v{v}" + ("（凍結後系統代碼改過，成交待 verify 確認）" if dc else "")
        return {"status": "frozen", "label": label, "version": v, "deps_changed": dc, **out}
    return {"status": "mismatch", "label": f"與凍結版本 v{v} 不一致", "version": v, **out}


def freeze_eligibility(code_dir: Path, *, lint_report=None) -> dict:
    """Describe the same ordinary guards enforced by freeze(), without writing files."""
    from .lint import lint
    from ..genflow import state as gen_state

    code_dir = Path(code_dir)
    reasons = []
    state_path = code_dir / gen_state.STATE_NAME
    if state_path.exists() or state_path.is_symlink():
        if state_path.is_symlink() or not state_path.is_file():
            reasons.append("流程狀態檔不是一般檔案，不能確認抽查結論")
        else:
            managed_state = gen_state.read(code_dir)
            if managed_state is None:
                reasons.append("流程狀態檔無法讀取，不能確認抽查結論")
            elif (issue := gen_state.review_freeze_issue(managed_state)):
                reasons.append(issue)
    rep = lint_report or lint(code_dir)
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
    return {"eligible": not reasons, "reasons": reasons, "version": rep.version,
            "sheet_sha256": sh, "code_sha256": cs}


def freeze(code_dir: Path, *, lint_report=None, today: str | None = None) -> dict:
    """條件都滿足就寫凍結.json 並更新規則單的狀態與凍結記錄；否則拋 FreezeRefused（列出全部原因）。"""
    from .lint import lint

    code_dir = Path(code_dir)
    rep = lint_report or lint(code_dir)
    eligibility = freeze_eligibility(code_dir, lint_report=rep)
    reasons = eligibility["reasons"]
    sh, cs = rep.sheet_sha256, rep.code_sha256
    vr = read_verify(code_dir)
    fz = read_freeze(code_dir) or {}
    if fz.get("corrupt"):
        fz = {}
    cur = fz.get("current")
    if reasons:
        raise FreezeRefused(reasons)

    sheet = parse(code_dir / SHEET_NAME)
    now = datetime.now(timezone.utc)
    rec = {"version": rep.version, "date": today or now.date().isoformat(),
           "frozen_at": now.isoformat(timespec="seconds"), "sheet_sha256": sh, "code_sha256": cs,
           "rule_ids": sorted({r.id for r in sheet.rules} | {q.id for q in sheet.questions}
                              | {r.key for r in sheet.rulings}),
           "verify_time": vr.get("time"),
           # 依賴與成交指紋：見 DEP_FILES 上方說明
           "deps": vr.get("deps"), "trades_sha256": vr.get("trades_sha256"),
           "data_range": vr.get("data_range")}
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
