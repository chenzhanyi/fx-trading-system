"""python -m fx strategy retune：把調參段選出的參數凍結為新版本（2026-11-23 篩選改進計劃）。

只改參數預設值，不改規則文字與邏輯：
- 規則單「參數表」的預設值一格、strategy.py 的 DEFAULTS 字面值（兩處必須一致，lint C02 守著）；
- 對已核對的舊凍結檔，將借用預設值的參數界限固定在原值，保留原允許範圍。
- 基本信息的版本 +1、狀態改「草稿」，裁定記錄追加一條說明；
- 每個值必須落在規則單宣告的允許範圍內、型別與原預設值相同（整數仍是整數）；
  開關／類別型參數、範圍寫「固定」的參數不調。

順序（v2 家族升版規則要求「先申報並提交理由，再編輯」）：
  1. 檢查：當前凍結版本乾淨、舊凍結檔已在 Git HEAD；
  2. 備份 規則單.md / strategy.py / 凍結.json / 校驗記錄.json；
  3. 用篩選端的 declare_upgrade 登記升版理由（change_category=rule_parameter_adjustment）；
  4. git add + git commit 只提交那份理由文件；
  5. 改參數表、DEFAULTS、版本、狀態、裁定記錄；
  6. lint → verify（settings 的 gen.verify_start ~ gen.verify_end，須在調參段內）→ freeze（freeze 綁定理由）。
第 5–6 步任何一步失敗都從備份還原三份文件，策略回到原凍結版本；理由登記不可撤回，
但同樣的參數與理由重跑時會原樣沿用（declare_upgrade 冪等），不再多佔升版次數。
"""
from __future__ import annotations

import ast
import hashlib
import math
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .sheet import (CODE_NAME, SHEET_NAME, Sheet, normalized_text, param_default, param_range, parse,
                    parse_number)

FREEZE_NAME = "凍結.json"
VERIFY_NAME = "校驗記錄.json"
BACKUP_FILES = (SHEET_NAME, CODE_NAME, FREEZE_NAME, VERIFY_NAME)
CHANGE_CATEGORY = "rule_parameter_adjustment"
CO_AUTHOR = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"


class RetuneRefused(Exception):
    pass


class RetuneStorageError(RetuneRefused):
    """The Git operation failed before its receipt could be confirmed."""


# ── 參數值 ───────────────────────────────────────────────
def parse_assignments(items) -> dict:
    """CLI 的 k=v 列表 → {k: int|float}。"""
    out = {}
    for item in items or []:
        if not isinstance(item, str) or "=" not in item:
            raise RetuneRefused(f"參數應寫成 名=值：{item!r}")
        k, v = item.split("=", 1)
        k, v = k.strip(), v.strip()
        num = parse_number(v)
        if num is None:
            try:
                num = float(v)
            except ValueError:
                raise RetuneRefused(f"{k} 的值 {v!r} 不是數字（開關／類別型參數不調）") from None
        if k in out:
            raise RetuneRefused(f"參數 {k} 給了兩次")
        out[k] = num
    if not out:
        raise RetuneRefused("至少給一個參數")
    return out


def _finite(v) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v))


def format_value(v, is_int: bool) -> str:
    if is_int:
        return str(int(v))
    s = repr(float(v))
    if "e" in s or "E" in s or "inf" in s or "nan" in s:
        import numpy as np
        s = np.format_float_positional(float(v), trim="0")
    return s


def find_defaults_node(source: str) -> ast.Dict:
    tree = ast.parse(source)
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else (
            [node.target] if isinstance(node, ast.AnnAssign) else [])
        if any(isinstance(t, ast.Name) and t.id == "DEFAULTS" for t in targets):
            if not isinstance(node.value, ast.Dict):
                raise RetuneRefused("strategy.py 的 DEFAULTS 不是字面字典，不能安全改值")
            return node.value
    raise RetuneRefused("strategy.py 沒有頂層 DEFAULTS")


def read_defaults(source: str) -> dict:
    node = find_defaults_node(source)
    try:
        return ast.literal_eval(node)
    except ValueError:
        raise RetuneRefused("strategy.py 的 DEFAULTS 含非字面值，不能安全改值") from None


def check_values(sheet, defaults: dict, values: dict) -> dict:
    """驗證新值：在參數表與 DEFAULTS 裡、數字型、非固定、型別一致、在允許範圍內。

    返回 {名: {"from": 原值, "to": 新值(已規整型別), "is_int": bool}}，只含真的改變的參數。
    """
    params = {p.name: p for p in sheet.params}
    changes = {}
    for name, value in values.items():
        p = params.get(name)
        if p is None or name not in defaults:
            raise RetuneRefused(f"參數 {name} 不在參數表或 DEFAULTS 裡")
        current = param_default(p)
        if isinstance(current, bool) or isinstance(defaults[name], bool) or current is None:
            raise RetuneRefused(f"{name} 是開關／類別型參數，不調")
        rng = param_range(p)
        if rng is None or rng[0] == rng[1]:
            raise RetuneRefused(f"{name} 的允許範圍是「{p.range_raw}」（固定或格式不對），不調")
        if not _finite(value):
            raise RetuneRefused(f"{name} 的新值 {value!r} 不是有限數字")
        is_int = isinstance(current, int)
        if is_int:
            if float(value) != int(float(value)):
                raise RetuneRefused(f"{name} 是整數參數，新值 {value} 不是整數")
            value = int(float(value))
        else:
            value = float(value)
        lo, hi = rng
        if not lo <= value <= hi:
            raise RetuneRefused(f"{name} 的新值 {value} 不在允許範圍 {p.range_raw} 內")
        if float(defaults[name]) != float(current):
            raise RetuneRefused(f"{name} 的 DEFAULTS 與參數表不一致，先修好再調")
        if float(value) != float(current):
            changes[name] = {"from": current, "to": value, "is_int": is_int}
    if not changes:
        raise RetuneRefused("新值與目前預設值完全相同，不需要升版")
    return changes


# ── 文本編輯 ─────────────────────────────────────────────
def edit_defaults_source(source: str, changes: dict) -> str:
    """只替換 DEFAULTS 字典裡對應鍵的值字面量（按 AST 位置），其他字節不動。"""
    node = find_defaults_node(source)
    spans = {}
    for k, v in zip(node.keys, node.values):
        if isinstance(k, ast.Constant) and k.value in changes:
            if k.value in spans:
                raise RetuneRefused(f"DEFAULTS 的鍵 {k.value} 重複")
            spans[k.value] = (v.lineno, v.col_offset, v.end_lineno, v.end_col_offset)
    missing = set(changes) - set(spans)
    if missing:
        raise RetuneRefused(f"DEFAULTS 裡找不到 {sorted(missing)}")
    lines = source.splitlines(keepends=True)
    # 由後往前改，前面的位置不受影響；列位移是 UTF-8 字節位移
    for name, (l0, c0, l1, c1) in sorted(spans.items(), key=lambda kv: kv[1], reverse=True):
        if l0 != l1:
            raise RetuneRefused(f"DEFAULTS[{name!r}] 的值跨行，不能安全改值")
        raw = lines[l0 - 1].encode("utf-8")
        new = format_value(changes[name]["to"], changes[name]["is_int"]).encode("utf-8")
        lines[l0 - 1] = (raw[:c0] + new + raw[c1:]).decode("utf-8")
    out = "".join(lines)
    got = read_defaults(out)
    want = read_defaults(source)
    for name, ch in changes.items():
        want[name] = ch["to"]
    if got != want or any(type(got[k]) is not type(want[k]) for k in want):
        raise RetuneRefused("內部錯誤：改寫 DEFAULTS 後的內容與預期不符，未寫入")
    return out


# 以完整的 v1 程式指紋登記對應的規則單指紋、需寫入 RANGES 的參數，以及已核對的界限讀取位置。
# 同名變數也可能用於交易計算，此處只處理這些凍結原件。升版後界限已有自己的值，無需再次轉換。
_FROZEN_RANGE_UPGRADES = {
    # yt_zf8ukpqau8m_715b_i01 [X1]。rr_min 同時決定上限和步距起點。
    "9cee6cdf440862445e08ddc19dd5b95bc892d85e8713a8a897b73739f3c1f16c": (
        "4098bad456ac28fa1f93404c2090fb87cf06fe0661b2e0a8ac6867bb33beff59",
        ("target_rr",),
        (('rr_min = DEFAULTS["target_rr"]', 'rr_min = RANGES["target_rr"][0]'),),
    ),
    # yt_tsg_oc0j4f0_b3a3_i01 [X1]。建構式的判斷和錯誤訊息共用下限，params.get 仍讀新版預設。
    "f6ccb948a2cef77fd89717ebd1efae9e0c49388ed3c17516c129f45f572b25e9": (
        "06a556c9fec389c2a0d2861fd435141b2e8cfe0ceae904a89b162db80a945aab",
        ("tp_rr",),
        (('if not DEFAULTS["tp_rr"] <= tp_rr', 'if not RANGES["tp_rr"][0] <= tp_rr'),
         ("{DEFAULTS['tp_rr']} 和 {tp_rr_max}", "{RANGES['tp_rr'][0]} 和 {tp_rr_max}")),
    ),
    # yt_xd1n7eb4pes_89ad_i02。BAR_RANGES 的兩個整數上限，在首次升版時一同與預設值分開。
    "91971fd15628d007615be308ae82c1bdd3c2f311cc645994923623afa8f08630": (
        "12d91b01888ca996b91df24946e3e2bb061cf6560694555160e853204ad971c5",
        ("momentum_bars", "reclaim_bars"),
        (('(2 + 1, DEFAULTS["momentum_bars"])', '(2 + 1, RANGES["momentum_bars"][1])'),
         ('(1, DEFAULTS["reclaim_bars"])', '(1, RANGES["reclaim_bars"][1])')),
    ),
    # yt_cswc2wwbhhe_b1b1_i01 [X2]。規則單明列 20、50–100、200，50 是中段下限。
    "38c3438b06da05c639be357d2c6c01e8c36d6ae437214f3d1e85c3e39fea0d7f": (
        "7af1fa899da79943b8b14f77d06ea49392c1926f88214ee4c9b4cc9d3ea49f64",
        (),
        (('TRAIL_MEDIUM_MIN = DEFAULTS["trail_period"]', 'TRAIL_MEDIUM_MIN = 50'),),
    ),
}


def prepare_retune_source(source: str, sheet: Sheet, values: dict) -> tuple[dict, str]:
    """以原規則單驗證選參，在記憶體準備新版程式，供升版前檢查及正式寫檔共用。"""
    changes = check_values(sheet, read_defaults(source), values)
    upgrade = _FROZEN_RANGE_UPGRADES.get(hashlib.sha256(source.encode("utf-8")).hexdigest())
    if upgrade is not None:
        sheet_hash, range_names, replacements = upgrade
        if hashlib.sha256(normalized_text(sheet.text).encode("utf-8")).hexdigest() != sheet_hash:
            raise RetuneRefused("這份舊策略借用 DEFAULTS 作為參數界限，規則單與核對過的凍結版本不同，須人工複審")
        for old, new in replacements:
            if source.count(old) != 1:
                raise RetuneRefused("無法核實舊策略的參數界限讀取位置，須人工複審")
            source = source.replace(old, new, 1)
        if range_names:
            params = sheet.param_map()
            ranges = {name: param_range(params[name]) for name in range_names}
            lines = source.splitlines(keepends=True)
            lines.insert(find_defaults_node(source).end_lineno, f"RANGES = {ranges!r}\n")
            source = "".join(lines)
    return changes, edit_defaults_source(source, changes)


def _cells(line: str) -> list[str]:
    return line.strip().strip("|").split("|")


def next_question_number(sheet, freeze_payload: dict | None) -> int:
    used = {int(q.id[1:]) for q in sheet.questions if re.fullmatch(r"Q\d+", q.id)}
    for rec in sheet.rulings:
        m = re.match(r"Q(\d+)", rec.key)
        if m:
            used.add(int(m.group(1)))
    for h in (freeze_payload or {}).get("history", []) or []:
        for rid in h.get("rule_ids") or []:
            m = re.fullmatch(r"Q(\d+)", str(rid))
            if m:
                used.add(int(m.group(1)))
    return max(used, default=0) + 1


def edit_sheet_text(text: str, changes: dict, new_version: int, ruling_line: str) -> str:
    """改參數表預設值、版本、狀態（草稿），在裁定記錄段尾追加一條；其他文字不動。"""
    cells = {name: {1: format_value(ch["to"], ch["is_int"])} for name, ch in changes.items()}
    return edit_param_cells(text, cells, new_version, ruling_line)


def edit_param_cells(text: str, updates: dict, new_version: int, ruling_line: str) -> str:
    """參數表指定格（{名: {欄序: 新文字}}，欄序 1=預設值、2=允許範圍）、版本、狀態（草稿）與裁定記錄；其他文字不動。"""
    changes = updates
    lines = text.replace("\r\n", "\n").split("\n")
    section = None
    done_params, done_version, done_status = set(), False, False
    ruling_start = ruling_end = None
    for i, s in enumerate(lines):
        if s.startswith("## "):
            if section == "裁定記錄" and ruling_end is None:
                ruling_end = i
            section = s[3:].strip()
            if section == "裁定記錄":
                ruling_start = i
            continue
        if section == "基本信息" and s.strip().startswith("|"):
            cells = _cells(s)
            if len(cells) >= 2 and cells[0].strip() == "版本":
                lines[i] = f"| 版本 | {new_version} |"
                done_version = True
            elif len(cells) >= 2 and cells[0].strip() == "狀態":
                lines[i] = "| 狀態 | 草稿 |"
                done_status = True
        elif section == "參數表" and s.strip().startswith("|"):
            cells = _cells(s)
            name = cells[0].strip() if cells else ""
            if len(cells) == 5 and name in changes:
                if name in done_params:
                    raise RetuneRefused(f"參數表裡 {name} 出現兩次")
                for col, value in changes[name].items():
                    cells[col] = f" {value} "
                lines[i] = "|" + "|".join(cells) + "|"
                done_params.add(name)
    if section == "裁定記錄" and ruling_end is None:
        ruling_end = len(lines)
    if not done_version or not done_status:
        raise RetuneRefused("規則單基本信息缺版本或狀態一行")
    if done_params != set(changes):
        raise RetuneRefused(f"參數表裡找不到 {sorted(set(changes) - done_params)}")
    if ruling_start is None:
        raise RetuneRefused("規則單沒有「## 裁定記錄」段")
    body = [s for s in lines[ruling_start + 1:ruling_end] if s.strip() not in ("無", "無。")]
    while body and not body[-1].strip():
        body.pop()
    while body and not body[0].strip():
        body.pop(0)
    new_body = [""] + body + ([""] if body else []) + [ruling_line, ""]
    out = lines[:ruling_start + 1] + new_body + lines[ruling_end:]
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + "\n"


# ── Git ──────────────────────────────────────────────────
def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", "-C", str(root), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and r.returncode:
        raise RetuneStorageError(f"git {' '.join(args[:2])} 失敗：{r.stderr.decode(errors='replace')[-300:]}")
    return r


def _head_blob(root: Path, rel: str) -> bytes | None:
    r = _git(root, "cat-file", "blob", f"HEAD:{rel}", check=False)
    return r.stdout if r.returncode == 0 else None


def check_frozen_committed(root: Path, code_dir: Path, current: dict) -> None:
    """升版理由的驗證要求：提交理由時，Git 裡的舊凍結規則單與 strategy.py 就是凍結版本。"""
    rel = code_dir.resolve().relative_to(root.resolve()).as_posix()
    sheet = _head_blob(root, f"{rel}/{SHEET_NAME}")
    code = _head_blob(root, f"{rel}/{CODE_NAME}")
    if sheet is None or code is None:
        raise RetuneRefused(f"{rel} 的凍結檔不在 Git HEAD；升版前須先提交凍結版本")
    sheet_hash = hashlib.sha256(normalized_text(sheet.decode("utf-8")).encode("utf-8")).hexdigest()
    if sheet_hash != current.get("sheet_sha256") or hashlib.sha256(code).hexdigest() != current.get("code_sha256"):
        raise RetuneRefused(f"Git HEAD 裡的 {rel} 不是凍結版本 v{current.get('version')}；先提交凍結版本再升版")


def commit_reason_file(root: Path, rel: str, message: str) -> str:
    """只提交理由文件一個路徑（git commit -- <path> 不帶走其他已暫存的改動）。已原樣提交過則跳過。"""
    path = root / rel
    raw = path.read_bytes()
    if _head_blob(root, rel) == raw:
        return _git(root, "log", "-1", "--format=%H", "--", rel).stdout.decode().strip()
    _git(root, "add", "--", rel)
    _git(root, "commit", "-m", message, "--", rel)
    return _git(root, "rev-parse", "HEAD").stdout.decode().strip()


# ── 主流程 ───────────────────────────────────────────────
def _backup(code_dir: Path, backup_dir: Path) -> dict:
    backup_dir.mkdir(parents=True, exist_ok=False)
    present = {}
    for name in BACKUP_FILES:
        src = code_dir / name
        present[name] = src.is_file()
        if present[name]:
            shutil.copy2(src, backup_dir / name)
    return present


def _restore(code_dir: Path, backup_dir: Path, present: dict) -> None:
    for name, existed in present.items():
        if existed:
            shutil.copy2(backup_dir / name, code_dir / name)
        elif (code_dir / name).exists():
            (code_dir / name).unlink()


def _default_verify_range() -> tuple[str, str]:
    from ..data.config import settings
    gen = settings().get("gen") or {}
    return str(gen.get("verify_start") or "2017-01-01"), str(gen.get("verify_end") or "2020-01-01")


def tested_variant_text(changes: dict) -> str:
    parts = "、".join(f"{k}={format_value(v['to'], v['is_int'])}" for k, v in sorted(changes.items()))
    return f"只改參數預設值：{parts}；規則文字、其他參數與實現邏輯不變"


def retune(code_dir, params: dict, *, reason: str, symbol: str | None = None,
           expected_version: int | None = None, repo_root=None, ledger_path=None,
           verify_range: tuple[str, str] | None = None, backup_root=None, today: str | None = None,
           progress=print, lint_fn=None, verify_fn=None, freeze_fn=None, declare_fn=None, before_write=None) -> dict:
    """見模組說明。成功返回升版摘要；任何前置條件不滿足拋 RetuneRefused（文件未改或已還原）。"""
    from ..data import config
    from .freeze import FreezeRefused, freeze_status, read_freeze

    code_dir = Path(code_dir)
    root = Path(repo_root or config.ROOT).resolve()
    if not isinstance(reason, str) or not reason.strip():
        raise RetuneRefused("須寫升版理由（--reason）")
    try:
        code_dir.resolve().relative_to(root / "strategies")
    except ValueError:
        raise RetuneRefused("策略目錄必須在專案的 strategies/ 之下") from None
    status = freeze_status(code_dir)
    if status["status"] != "frozen" or status.get("deps_changed"):
        raise RetuneRefused(f"策略目前不是乾淨的凍結狀態（{status.get('label')}）；"
                            "若上次升版中斷，請從 .cache/retune-backups/ 還原後再試")
    payload = read_freeze(code_dir) or {}
    current = payload.get("current") or {}
    old_version = int(current["version"])
    if expected_version is not None and old_version != int(expected_version):
        raise RetuneRefused(f"目前凍結版本是 v{old_version}，不是預期的 v{expected_version}")
    sheet = parse(code_dir / SHEET_NAME)
    symbol = symbol or sheet.info_value("品種")
    # 程式指紋以原始字節計算，保留來源換行以便核對。
    source = (code_dir / CODE_NAME).read_bytes().decode("utf-8")
    changes, new_source = prepare_retune_source(source, sheet, dict(params))
    new_version = old_version + 1
    check_frozen_committed(root, code_dir, current)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_dir = Path(backup_root or root / ".cache" / "retune-backups") / code_dir.name / f"{stamp}-v{old_version}"
    present = _backup(code_dir, backup_dir)
    progress(f"已備份到 {backup_dir}")

    variant = tested_variant_text(changes)
    from ..screen.v2_lineage import LineageError
    if declare_fn is None:
        from ..screen.v2_upgrade import declare_upgrade as declare_fn
        from ..screen.v2_upgrade import ensure_family_registered
        # 新生成的 v1 從未送篩，家族尚未登記；按篩選端同一口徑先登記當前凍結版本（不預約第一輪）。
        try:
            if ensure_family_registered(code_dir, symbol, ledger_path=ledger_path):
                progress(f"家族尚未登記，已按篩選端口徑登記當前凍結版本 v{old_version}（未預約第一輪）")
        except LineageError as exc:
            raise RetuneRefused(f"升版理由沒有登記：{exc}") from exc
    try:
        intent = declare_fn(code_dir, symbol=symbol, rationale=reason.strip(), tested_variant=variant,
                            ledger_path=ledger_path, change_category=CHANGE_CATEGORY)
    except LineageError as exc:
        raise RetuneRefused(f"升版理由沒有登記：{exc}") from exc
    declaration = ((intent or {}).get("source_evidence") or {}).get("upgrade_declaration") or {}
    reason_doc = declaration.get("reason_doc")
    if not isinstance(reason_doc, str) or not reason_doc:
        raise RetuneRefused("升版登記沒有返回理由文件路徑")
    message = (f"{code_dir.name} 升版理由登記：參數調優 v{old_version}→v{new_version}（{variant}）\n\n{CO_AUTHOR}\n")
    reason_commit = commit_reason_file(root, reason_doc, message)
    progress(f"已提交理由文件 {reason_doc}（{reason_commit[:12]}）")

    today = today or datetime.now(timezone.utc).date().isoformat()
    olds = "、".join(f"{k}={format_value(v['from'], v['is_int'])}" for k, v in sorted(changes.items()))
    news = "、".join(f"{k}={format_value(v['to'], v['is_int'])}" for k, v in sorted(changes.items()))
    qn = next_question_number(sheet, payload)
    ruling = (f"- **Q{qn}**（{today}）參數調優升版 v{old_version}→v{new_version}：按用戶 2026-11-23 裁定的篩選改進計劃，"
              f"第一批只用調參段選參後改預設值 {news}（原 {olds}）；規則文字與實現邏輯不變。"
              f"理由：{reason.strip()}。升版理由文件 {reason_doc}。")
    try:
        draft = edit_sheet_text((code_dir / SHEET_NAME).read_text(encoding="utf-8"), changes, new_version, ruling)
        if before_write is not None:
            before_write(draft, new_source)
        (code_dir / SHEET_NAME).write_text(draft, encoding="utf-8")
        (code_dir / CODE_NAME).write_bytes(new_source.encode("utf-8"))
        if lint_fn is None:
            from .lint import lint as lint_fn
        rep = lint_fn(code_dir)
        if rep.errors:
            raise RetuneRefused("lint 有錯誤：" + "；".join(i.msg for i in rep.errors[:5]))
        start, end = verify_range or _default_verify_range()
        if verify_fn is None:
            from .verify import verify as real_verify

            def verify_fn(d, s, e, lint_report):
                return real_verify(d, s, e, lint_report=lint_report, progress=lambda *_: None)
        record = verify_fn(code_dir, start, end, rep)
        if not record.get("passed"):
            bad = [c.get("name") for c in record.get("checks", []) if not c.get("passed")]
            raise RetuneRefused("verify 沒有全部通過" + (f"：{'、'.join(map(str, bad))}" if bad else ""))
        if freeze_fn is None:
            from .freeze import freeze as freeze_fn
        rec = freeze_fn(code_dir)
    except FreezeRefused as exc:
        _restore(code_dir, backup_dir, present)
        raise RetuneRefused("不能凍結：" + "；".join(map(str, exc.args[0] if exc.args else []))) from exc
    except RetuneRefused:
        _restore(code_dir, backup_dir, present)
        raise
    except Exception:
        _restore(code_dir, backup_dir, present)
        raise
    progress(f"已凍結 {code_dir.name} v{rec['version']}")
    return {"code": code_dir.name, "symbol": symbol, "from_version": old_version, "to_version": int(rec["version"]),
            "params": {k: {"from": v["from"], "to": v["to"]} for k, v in sorted(changes.items())},
            "reason_doc": reason_doc, "reason_commit": reason_commit, "backup_dir": str(backup_dir),
            "verify_range": [start, end], "ruling_id": f"Q{qn}"}
