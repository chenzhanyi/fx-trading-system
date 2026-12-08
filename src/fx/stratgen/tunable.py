"""參數全固定的已凍結策略轉成可調參數版本（用戶 2026-12-08 裁定：調參是每個策略必經的一步）。

只把參數表裡「固定」的數字門檻／開關改成允許範圍，其他一律不動：
- 規則單：參數表「允許範圍」一格、基本信息的版本 +1、狀態改「草稿」，裁定記錄追加一條說明；
  預設值、規則正文、出處欄都不變；
- strategy.py：加（或補）頂層 `RANGES` 字典，`DEFAULTS` 不變。舊的參數全固定實現多半在構造時拒收預設值以外的值、
  交易邏輯直接讀 `DEFAULTS`，調參無從生效；這種情形由 implement_fn（生成流程的寫實現代理）只改參數處理：
  構造時接受範圍內的值並在邏輯裡用傳入值、越界拒收。交易邏輯是否被動到，以下一條的逐筆成交核對把關；
- 在原版校驗用的同一段區間上重跑校驗，成交必須與原版凍結時逐筆相同（trades_sha256 相同），才凍結為新版本；
  凍結後依參數範圍自然歸為 B 類，接上既有的調優自動登記。

已登記兩輪制家族的（原版曾送篩），先用篩選端的升版申報登記這次「流程遷移」並提交理由文件：家族改列 B 類、
轉換前版本封存為歷史、不計入家族升版次數；若原版的 A1 九年評估已看過驗證段的整體結果，記在家族帳本與理由文件裡。
任何一步失敗都從備份還原規則單、strategy.py、凍結.json、校驗記錄.json，策略回到原凍結版本（理由登記冪等，可重跑）。
"""
from __future__ import annotations

import ast
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .retune import (BACKUP_FILES, CO_AUTHOR, RetuneRefused, _backup, _restore, check_frozen_committed,
                     commit_reason_file, edit_param_cells, find_defaults_node, format_value, next_question_number)
from .sheet import CODE_NAME, FIXED_WORD, SHEET_NAME, normalized_text, param_default, param_range, parse

__all__ = ["TunableRefused", "candidate_reason", "fixed_params", "check_proposal", "convert", "BACKUP_FILES"]

FREEZE_NAME = "凍結.json"
VERIFY_NAME = "校驗記錄.json"
RECORD_NAME = "篩選記錄.json"


class TunableRefused(RetuneRefused):
    pass


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def fixed_params(sheet) -> list:
    """參數表裡允許範圍寫「固定」的參數（依表序）。"""
    return [p for p in sheet.params if p.range_raw.strip() == FIXED_WORD]


def has_tunable_numeric(sheet) -> bool:
    for p in sheet.params:
        rng, dv = param_range(p), param_default(p)
        if _is_number(dv) and rng is not None and rng[0] != rng[1]:
            return True
    return False


def _read_json(path: Path):
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def candidate_reason(code_dir) -> str | None:
    """需要轉調參就回傳類別（"A"：參數全固定的 A 類；"legacy"：生成流程產出、參數全固定、未分類的凍結版本）；否則 None。

    只看凍結檔與規則單，不讀任何成績。規則單或 strategy.py 與凍結版本不一致（正在改）時不算。
    """
    from .freeze import freeze_status
    code_dir = Path(code_dir)
    payload = _read_json(code_dir / FREEZE_NAME)
    current = payload.get("current") if isinstance(payload, dict) else None
    if not isinstance(current, dict):
        return None
    meta = current.get("screen_v2")
    if isinstance(meta, dict):
        if meta.get("classification") != "A":
            return None
        kind = "A"
    else:
        # 未分類（沒有兩輪制來源證據）：只收生成流程產出、有原始想法的；手寫示例不動。
        from ..genflow import state as gen_state
        if (not (code_dir / gen_state.STATE_NAME).is_file()
                or not (code_dir / gen_state.SOURCE_DIR / gen_state.ORIGINAL_NAME).is_file()):
            return None
        kind = "legacy"
    try:
        sheet = parse(code_dir / SHEET_NAME)
        if not sheet.params or has_tunable_numeric(sheet):
            return None
        if not any(_is_number(param_default(p)) for p in fixed_params(sheet)):
            return None
        if freeze_status(code_dir).get("status") != "frozen":
            return None
    except (OSError, ValueError):
        return None
    return kind


def check_proposal(sheet, proposal) -> dict:
    """驗證 AI 給的範圍：{名稱: "最小–最大" 或 "false–true"}。只接受目前「固定」的參數；
    預設值須落在範圍內、最小值小於最大值；兩端都是整數才按整數參數處理。至少要有一個數字參數變成可調。

    返回 {名稱: {"range": 規整後文字, "bounds": (最小, 最大)}}。
    """
    if not isinstance(proposal, dict) or not proposal:
        raise TunableRefused("沒有收到任何參數範圍")
    params = sheet.param_map()
    fixed = {p.name for p in fixed_params(sheet)}
    out = {}
    for name, raw in proposal.items():
        if not isinstance(name, str) or name not in params:
            raise TunableRefused(f"參數 {name!r} 不在參數表裡")
        if name not in fixed:
            raise TunableRefused(f"參數 {name} 的允許範圍不是「{FIXED_WORD}」，不在這次轉換範圍內")
        if not isinstance(raw, str) or not raw.strip():
            raise TunableRefused(f"參數 {name} 的範圍應寫成文字「最小–最大」")
        text = raw.strip().replace("—", "–").replace(" - ", "–")
        if text == FIXED_WORD:
            continue
        p = params[name]
        probe = type(p)(name=p.name, default_raw=p.default_raw, range_raw=text, meaning=p.meaning,
                        source_raw=p.source_raw, line=p.line)
        dv, rng = param_default(p), param_range(probe)
        if dv is None:
            raise TunableRefused(f"參數 {name} 的預設值不是數字或開關")
        if rng is None:
            raise TunableRefused(f"參數 {name} 的範圍「{raw}」格式不對：數字寫「最小–最大」（長橫），開關寫「false–true」")
        lo, hi = rng
        if isinstance(dv, bool):
            out[name] = {"range": "false–true", "bounds": (False, True)}
            continue
        if not lo < hi:
            raise TunableRefused(f"參數 {name} 的範圍最小值須小於最大值")
        if not lo <= dv <= hi:
            raise TunableRefused(f"參數 {name} 的預設值 {dv} 不在範圍 {text} 內（預設值不能改）")
        # 預設值寫成整數（例如倍數 1、盈虧比 2）不代表參數只能取整數：範圍兩端是整數才按整數參數處理，
        # 否則按小數參數處理（預設值文字照舊不動）。
        is_int = isinstance(dv, int) and isinstance(lo, int) and isinstance(hi, int)
        lo, hi = (int(lo), int(hi)) if is_int else (float(lo), float(hi))
        out[name] = {"range": f"{format_value(lo, is_int)}–{format_value(hi, is_int)}", "bounds": (lo, hi)}
        if isinstance(dv, int) and not is_int:
            # 預設值寫法跟著改成小數（1 → 1.0，數值不變），規則單與 DEFAULTS 的寫法才一致（lint S12／C02）。
            out[name]["float_default"] = float(dv)
    if not any(_is_number(param_default(params[n])) for n in out):
        raise TunableRefused("至少要讓一個數字參數有允許範圍（調參是每個策略必經的一步）")
    return out


def _find_ranges_node(tree):
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else (
            [node.target] if isinstance(node, ast.AnnAssign) else [])
        if any(isinstance(t, ast.Name) and t.id == "RANGES" for t in targets):
            return node
    return None


def add_ranges_source(source: str, bounds: dict) -> str:
    """只在 DEFAULTS 之後加頂層 `RANGES`（已有就合併改寫那一條語句），其他字節不動。"""
    from .retune import read_defaults
    tree = ast.parse(source)
    node = _find_ranges_node(tree)
    lines = source.splitlines(keepends=True)
    merged = {}
    if node is not None:
        try:
            merged = ast.literal_eval(node.value)
        except ValueError:
            raise TunableRefused("strategy.py 的 RANGES 含非字面值，不能安全改寫") from None
        if not isinstance(merged, dict):
            raise TunableRefused("strategy.py 的 RANGES 不是字典")
    merged.update({k: tuple(v) for k, v in bounds.items()})
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    statement = f"RANGES = {merged!r}{newline}"
    if node is not None:
        lines[node.lineno - 1:node.end_lineno] = [statement]
    else:
        lines.insert(find_defaults_node(source).end_lineno, statement)
    out = "".join(lines)
    if read_defaults(out) != read_defaults(source):
        raise TunableRefused("內部錯誤：加 RANGES 後 DEFAULTS 變了，未寫入")
    return out


def _validation_seen(code_dir: Path, current: dict) -> dict:
    """原版的篩選記錄是否已看過驗證段的整體結果（只讀記錄的口徑與門狀態，不讀成績數字）。"""
    record = _read_json(code_dir / RECORD_NAME)
    if (not isinstance(record, dict) or record.get("version") != current.get("version")
            or record.get("sheet_sha256") != current.get("sheet_sha256")
            or record.get("code_sha256") != current.get("code_sha256")):
        return {"screened": False, "validation_seen": False}
    gates = record.get("gates") if isinstance(record.get("gates"), dict) else {}
    lineage = record.get("lineage") or {}
    nine_year = (record.get("ruleset_id") == "two_round_v2" and lineage.get("classification") == "A"
                 and bool({"development", "validate"} & set(record.get("ranges") or {})))  # A1 九年＝調參段＋驗證段
    gate_used = any((gates.get(g) or {}).get("status") in ("pass", "fail") for g in ("5", "A5"))
    return {"screened": True, "validation_seen": bool(nine_year or gate_used or record.get("validation_use")),
            "nine_year_window": bool(nine_year), "record_ruleset": record.get("ruleset_id"),
            "record_sha256": hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True,
                                                       separators=(",", ":"), default=str).encode()).hexdigest()}


def _registered_symbols(code_dir: Path, family_id: str | None, ledger_path) -> tuple[list[str], Path | None]:
    from ..screen.v2_upgrade import _ledger_path
    from ..screen.v2_lineage import LineageError, LineageLedger
    try:
        path = _ledger_path(ledger_path)
    except LineageError:
        return [], None
    if not path.is_file():
        return [], path
    ledger = LineageLedger(path)
    symbols = set(ledger.symbols_for_strategy_code(code_dir.name))
    if family_id:
        symbols |= set(ledger.symbols_for_family(family_id))
    return sorted(symbols), path


def declared_migration(code_dir, to_version: int) -> dict | None:
    """已申報過的轉換（重跑時沿用同一組範圍、說明與日期，申報與帳本登記才冪等）。"""
    code_dir = Path(code_dir)
    doc = _read_json(code_dir / f"screen_v2_upgrade_{code_dir.name}_v{int(to_version)}.json")
    migration = doc.get("migration") if isinstance(doc, dict) else None
    if (isinstance(migration, dict) and migration.get("schema") == "tunable_range_migration_v1"
            and isinstance(migration.get("ranges"), dict) and migration["ranges"]):
        return migration
    return None


def _default_verify(code_dir, start, end, lint_report):
    from .verify import verify
    return verify(code_dir, start, end, lint_report=lint_report, progress=lambda *_: None)


def convert(code_dir, proposal: dict, *, notes: dict | None = None, repo_root=None, ledger_path=None,
            backup_root=None, today: str | None = None, progress=print, lint_fn=None, verify_fn=None,
            freeze_fn=None, declare_fn=None, record_fn=None, implement_fn=None) -> dict:
    """見模組說明。成功返回轉換摘要；前置條件不滿足或任何一步失敗拋 TunableRefused（文件未改或已還原）。

    verify_fn(code_dir, start, end, lint_report) 須回傳寫好的校驗記錄（含 trades_sha256、data_range、passed）。
    record_fn(info | None) 在凍結前寫下轉換資訊（凍結時寫進來源證據），失敗還原時以 None 清掉。
    implement_fn(code_dir, ranges) 在新規則單與加了 RANGES 的 strategy.py 寫好後調用，可改寫 strategy.py 的參數處理；
    之後一律核對 DEFAULTS 與原版相同、lint 無錯、校驗全過（含範圍兩端可構造、越界被拒）、預設值下成交逐筆相同。
    """
    from ..data import config
    from .freeze import FreezeRefused, freeze_status, read_freeze, same_range

    code_dir = Path(code_dir)
    root = Path(repo_root or config.ROOT).resolve()
    try:
        code_dir.resolve().relative_to(root / "strategies")
    except ValueError:
        raise TunableRefused("策略目錄必須在專案的 strategies/ 之下") from None
    kind = candidate_reason(code_dir)
    if kind is None:
        raise TunableRefused("這個策略不是參數全固定的凍結版本，不需要轉調參")
    payload = read_freeze(code_dir) or {}
    current = payload.get("current") or {}
    if freeze_status(code_dir).get("deps_changed"):
        # 凍結後系統代碼改過：先在原區間對原版重新校驗；成交不變時校驗會記下確認過的系統代碼指紋。
        old_range = current.get("data_range") or {}
        if old_range.get("start") and old_range.get("end"):
            if lint_fn is None:
                from .lint import lint as lint_fn
            (verify_fn or _default_verify)(code_dir, old_range["start"], old_range["end"], lint_fn(code_dir))
        if freeze_status(code_dir).get("deps_changed"):
            raise TunableRefused("凍結後系統代碼改過，且原區間重新校驗未能確認成交不變；須人工核對後再轉調參")
        payload = read_freeze(code_dir) or {}
        current = payload.get("current") or {}
    old_version = int(current["version"])
    new_version = old_version + 1
    old_range = current.get("data_range") or {}
    if not current.get("trades_sha256") or not old_range.get("start") or not old_range.get("end"):
        raise TunableRefused("原版凍結記錄缺少校驗區間或成交指紋，無法核對轉換後成交不變")
    sheet = parse(code_dir / SHEET_NAME)
    symbol = sheet.info_value("品種")
    prior = declared_migration(code_dir, new_version)
    if prior is not None:
        # 已登記過的轉換申報不可改寫：重跑一律沿用當時的範圍、說明與日期。
        proposal, notes, today = dict(prior["ranges"]), dict(prior.get("notes") or {}), prior.get("date") or today
    changes = check_proposal(sheet, proposal)
    today = today or datetime.now(timezone.utc).date().isoformat()
    notes = {k: str(t).strip()[:200] for k, t in sorted((notes or {}).items())
             if k in changes and isinstance(t, str) and t.strip()}
    source = (code_dir / CODE_NAME).read_bytes().decode("utf-8")
    float_defaults = {k: v["float_default"] for k, v in changes.items() if "float_default" in v}
    if float_defaults:
        from .retune import edit_defaults_source
        source = edit_defaults_source(source, {k: {"to": v, "is_int": False} for k, v in float_defaults.items()})   # 只換寫法（1 → 1.0），之後的 DEFAULTS 比對以此為準
    new_source = add_ranges_source(source, {k: v["bounds"] for k, v in changes.items()})
    check_frozen_committed(root, code_dir, current)

    meta = current.get("screen_v2") if isinstance(current.get("screen_v2"), dict) else {}
    seen = _validation_seen(code_dir, current)
    variant = "只把參數表「固定」的允許範圍改成：" + "、".join(
        f"{k}={v['range']}" for k, v in sorted(changes.items())) + "；預設值、規則正文與交易邏輯不變（strategy.py 只加 RANGES）" + (
        "；預設值寫法改為小數（" + "、".join(f"{k} {format_value(v, False)}" for k, v in sorted(float_defaults.items()))
        + "，數值不變）" if float_defaults else "")
    migration = {"schema": "tunable_range_migration_v1", "ruling": "2026-12-08 用戶裁定：調參是每個策略必經的一步",
                 "from_kind": kind, "from_version": old_version, "to_version": new_version,
                 "from_sheet_sha256": current.get("sheet_sha256"), "from_code_sha256": current.get("code_sha256"),
                 "ranges": {k: v["range"] for k, v in sorted(changes.items())},
                 "notes": notes, "date": today,
                 "validation_seen": bool(seen.get("validation_seen")), "original_screening": seen,
                 "counts_toward_upgrade_limit": False}
    if prior is not None:
        # 已提交的申報文件不可改寫：重跑一律沿用當時寫下的遷移內容與試驗描述（判定口徑後來修正過也一樣；
        # 驗證段曝光以家族帳本為準，帳本可另行更正）。
        prior_doc = _read_json(code_dir / f"screen_v2_upgrade_{code_dir.name}_v{int(new_version)}.json") or {}
        migration = dict(prior)
        if isinstance(prior_doc.get("tested_variant"), str) and prior_doc["tested_variant"].strip():
            variant = prior_doc["tested_variant"]
        if seen.get("validation_seen") and not migration.get("validation_seen"):
            progress("提示：原申報記的驗證段曝光為否，現行判定為是；以家族帳本為準")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_dir = Path(backup_root or root / ".cache" / "tunable-backups") / code_dir.name / f"{stamp}-v{old_version}"
    present = _backup(code_dir, backup_dir)
    progress(f"已備份到 {backup_dir}")

    reason_doc = reason_commit = None
    symbols, resolved_ledger = _registered_symbols(code_dir, meta.get("family_id"), ledger_path)
    if symbols:
        # 原版已在兩輪制家族帳本裡（送篩過）：先申報並提交理由，再改文件（升版綁定要求這個順序）。
        if symbol not in symbols:
            raise TunableRefused(f"家族帳本裡的品種 {'、'.join(symbols)} 與規則單品種 {symbol} 不同，須人工處理")
        from ..screen.v2_lineage import LineageError
        if declare_fn is None:
            from ..screen.v2_upgrade import declare_upgrade as declare_fn
        rationale = ("流程遷移：用戶 2026-12-08 裁定取消參數全固定的直評路徑，所有策略都要調參；"
                     f"v{old_version} 參數全固定，轉成可調參數的 v{new_version} 後走調參、篩選。")
        try:
            intent = declare_fn(code_dir, symbol=symbol, rationale=rationale, tested_variant=variant,
                                ledger_path=resolved_ledger, migration=migration)
        except LineageError as exc:
            raise TunableRefused(f"轉換申報沒有登記：{exc}") from exc
        declaration = ((intent or {}).get("source_evidence") or {}).get("upgrade_declaration") or {}
        reason_doc = declaration.get("reason_doc")
        if not isinstance(reason_doc, str) or not reason_doc:
            raise TunableRefused("轉換申報沒有返回理由文件路徑")
        message = f"{code_dir.name} 轉調參申報：v{old_version}→v{new_version}（{variant}）\n\n{CO_AUTHOR}\n"
        reason_commit = commit_reason_file(root, reason_doc, message)
        progress(f"已提交理由文件 {reason_doc}（{reason_commit[:12]}）")
        migration = {**migration, "reason_doc": reason_doc}

    qn = next_question_number(sheet, payload)
    listed = "、".join(f"{k} {v['range']}" for k, v in sorted(changes.items()))
    seen_note = "原版九年整段評估已看過驗證段的整體結果，已記入家族帳本供日後判讀；保留段（2024 起）未被使用。" \
        if (migration["validation_seen"] or seen.get("validation_seen")) else ""
    ruling = (f"- **Q{qn}**（{today}）轉調參升版 v{old_version}→v{new_version}：按用戶 2026-12-08 裁定「調參是每個策略必經的一步」，"
              f"參數表原寫「{FIXED_WORD}」的允許範圍改為 {listed}（範圍由 AI 依參數含義給出）；預設值、規則正文與交易邏輯不變，"
              f"校驗區間成交與 v{old_version} 逐筆相同。" + seen_note
              + (f"轉換理由文件 {reason_doc}。" if reason_doc else ""))
    cells = {name: ({2: v["range"], 1: format_value(v["float_default"], False)} if "float_default" in v
                    else {2: v["range"]}) for name, v in changes.items()}

    def clear_record():
        if record_fn is not None:
            record_fn(None)

    try:
        draft = edit_param_cells((code_dir / SHEET_NAME).read_text(encoding="utf-8"), cells, new_version, ruling)
        (code_dir / SHEET_NAME).write_text(draft, encoding="utf-8")
        (code_dir / CODE_NAME).write_bytes(new_source.encode("utf-8"))
        if implement_fn is not None:
            implement_fn(code_dir, {k: v["range"] for k, v in sorted(changes.items())})
            new_source = (code_dir / CODE_NAME).read_bytes().decode("utf-8")
            from .retune import read_defaults
            if read_defaults(new_source) != read_defaults(source) or any(
                    type(a) is not type(b) for a, b in zip(read_defaults(new_source).values(), read_defaults(source).values())):
                raise TunableRefused("改寫參數處理時動到了 DEFAULTS；預設值不能改")
        if lint_fn is None:
            from .lint import lint as lint_fn
        rep = lint_fn(code_dir)
        if rep.errors:
            raise TunableRefused("lint 有錯誤：" + "；".join(i.msg for i in rep.errors[:5]))
        start, end = old_range["start"], old_range["end"]
        record = (verify_fn or _default_verify)(code_dir, start, end, rep)
        if not isinstance(record, dict) or not record.get("passed"):
            bad = [c.get("name") for c in (record or {}).get("checks", []) if not c.get("passed")]
            raise TunableRefused("校驗沒有全部通過" + (f"：{'、'.join(map(str, bad))}" if bad else ""))
        if not same_range(record.get("data_range"), old_range):
            raise TunableRefused("轉換後的校驗區間與原版不同，無法核對成交")
        if record.get("trades_sha256") != current.get("trades_sha256"):
            raise TunableRefused(f"預設值下的成交與 v{old_version} 凍結時不同；轉換只能改允許範圍，不能改交易行為")
        sheet_hash = hashlib.sha256(normalized_text(draft).encode("utf-8")).hexdigest()
        info = {**migration, "sheet_sha256": sheet_hash,
                "code_sha256": hashlib.sha256(new_source.encode("utf-8")).hexdigest(),
                "trades_sha256": record.get("trades_sha256"), "verify_range": [start, end]}
        if record_fn is not None:
            record_fn(info)
        if freeze_fn is None:
            from .freeze import freeze as freeze_fn
        rec = freeze_fn(code_dir)
        if (rec.get("screen_v2") or {}).get("classification") != "B":
            raise TunableRefused("凍結後沒有歸為可調參數的兩輪制版本，已還原")
    except FreezeRefused as exc:
        _restore(code_dir, backup_dir, present)
        clear_record()
        raise TunableRefused("不能凍結：" + "；".join(map(str, exc.args[0] if exc.args else []))) from exc
    except RetuneRefused as exc:
        _restore(code_dir, backup_dir, present)
        clear_record()
        if isinstance(exc, TunableRefused):
            raise
        raise TunableRefused(str(exc)) from exc
    except Exception:
        _restore(code_dir, backup_dir, present)
        clear_record()
        raise
    progress(f"已凍結 {code_dir.name} v{rec['version']}（可調參數）")
    return {"code": code_dir.name, "symbol": symbol, "from_kind": kind, "from_version": old_version,
            "to_version": int(rec["version"]), "ranges": {k: v["range"] for k, v in sorted(changes.items())},
            "validation_seen": bool(migration["validation_seen"] or seen.get("validation_seen")), "reason_doc": reason_doc,
            "reason_commit": reason_commit, "backup_dir": str(backup_dir), "verify_range": [start, end],
            "ruling_id": f"Q{qn}", "classification": (rec.get("screen_v2") or {}).get("classification")}
