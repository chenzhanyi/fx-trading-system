"""從原始想法另開一條生成任務，原策略與研究紀錄維持只讀。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import state
from .flow import FlowError
from ..screen.v2_lineage import default_family_id
from ..stratgen.sheet import parse


def _next_code(flow, code):
    base = code if len(code) <= 38 else code[:29] + "_" + hashlib.sha256(code.encode()).hexdigest()[:8]
    for n in range(1, 1_000_000):
        candidate = f"{base}_rg{n}"
        path = flow.root / candidate
        if candidate not in flow.reserved and not path.exists() and not path.is_symlink():
            return candidate
    raise FlowError(409, "無法分配新策略代號")


def _text(path: Path, limit: int) -> str:
    if path.is_symlink() or path.parent.is_symlink():
        raise FlowError(409, "策略來源不可為符號連結")
    if not path.is_file():
        return ""
    try:
        if path.stat().st_size > limit:
            raise FlowError(413, "原始說明超過生成服務的大小限制")
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise FlowError(409, "無法讀取策略來源，請檢查原件") from None


def _source(flow, code: str):
    directory = flow.root / code
    if code == "ma_cross":
        from ..strategies.ma_cross import DEFAULTS
        from ..strategies import ma_cross
        return "內置示例的規則與預設參數", {"text": "# 均線交叉\n" + (ma_cross.__doc__ or "")
            + "\n預設參數 " + json.dumps(DEFAULTS)}, {}, None
    if directory.is_symlink() or not directory.is_dir():
        raise FlowError(404, "找不到原策略")
    stored = directory / state.STATE_NAME
    if stored.is_symlink():
        raise FlowError(409, "無法核對原策略的生成記錄")
    task = state.read(directory) if stored.exists() else {}
    if task is None or task.get("code", code) != code:
        raise FlowError(409, "無法核對原策略的生成記錄")
    origin = task.get("origin")
    capture = task.get("source_capture")
    origin = {} if origin is None else origin
    capture = {} if capture is None else capture
    if not isinstance(origin, dict) or not isinstance(capture, dict):
        raise FlowError(409, "無法核對原策略的來源")
    limit = flow.cfg.upload_max_kb * 1024
    sheet = directory / "規則單.md"
    sheet_text = _text(sheet, limit)
    info = parse(sheet) if sheet_text else None
    # 早期手寫研究組曾借收件庫登記，沒有原件封存，仍有獨立的自寫說明。
    primary = directory / state.SOURCE_DIR / state.ORIGINAL_NAME
    text = ""
    if origin.get("research_group") and origin.get("registration_commit") and not capture:
        text = _text(primary, limit)
    if origin.get("kind") == "收件庫" or capture.get("kind") == "inbox":
        if "\n我方自寫。研究組「" in text and not origin.get("cot_binding"):
            return "研究組自寫原稿", {"text": text}, task, info
        key, fingerprint = origin.get("key"), origin.get("fingerprint")
        if not key or not fingerprint:
            raise FlowError(409, "原收件庫想法缺少識別資料，請先核對原件")
        # import_items 在提交時重新解析原檔、核對指紋與外部資料依賴。
        return "收件庫原始想法", {"source_ref": {"key": key, "fingerprint": fingerprint}}, task, info
    if capture:
        if capture.get("kind") != "manual":
            raise FlowError(409, "無法識別原策略的來源封存，請核對原件")
        raw = flow._verified_source_bytes(directory, capture)
        if len(raw) > limit:
            raise FlowError(413, "原始說明超過生成服務的大小限制")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise FlowError(409, "手動來源封存不是 UTF-8，請核對原件") from None
        # Reimport the original UTF-8 (including CRLF) through the current
        # scrubber and dependency checks; old redactions are irreversible.
        return "原始說明", {"text": text}, task, info
    if origin.get("source_archive"):
        raise FlowError(409, "原策略有來源封存但缺少匯入核驗記錄，請核對原件")
    text = _text(primary, limit)
    if text.strip():
        return "原始說明", {"text": text}, task, info
    if sheet_text.strip():
        return "現有規則單", {"text": sheet_text}, task, info
    if not (directory / "strategy.py").is_file() and not task:
        raise FlowError(404, "找不到原策略")
    return "補充策略思路", {}, task, info


def _prepare(flow, code):
    if not isinstance(code, str) or not state.CODE_RE.fullmatch(code):
        raise FlowError(400, "策略代號格式不對")
    label, material, task, sheet = _source(flow, code)
    source = task.get("origin") or {}
    family = (task.get("family_id") or source.get("family_id") or source.get("parent_family_id")
              or default_family_id(code))
    symbol = task.get("symbol") or (sheet.info_value("品種") if sheet else None)
    tf = task.get("tf_hint") if task else (sheet.info_value("判定週期") if sheet else None)
    next_code = _next_code(flow, code)
    models = {}
    for role in state.ROLES:
        provider, _, model, effort, _ = flow._execution(flow.root / next_code, role, None)
        models[role] = " ".join(x for x in (model or provider, effort) if x)
    origin = {"kind": "重新生成", "parent_code": code, "parent_version": sheet.version if sheet else None,
              "family_id": family, "regeneration_source": label, "requested_models": models}
    if source.get("title"):
        origin["title"] = str(source["title"])[:300]
    if "source_ref" in material:
        material["source_ref"]["symbol"] = symbol
        if source.get("symbol_from"):
            origin["symbol_from"] = source["symbol_from"]
    item = {**material, "code": next_code, "filename": next_code + ".md", "origin": origin,
            "symbol": symbol, "tf_hint": tf if tf in ("M1", "M5", "M15", "H1", "H4", "D1") else None}
    # GET 不回傳原件。提交只接受剛才核對過的來源、代號和模型，不能替換家族或冒用舊資格。
    revision = hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    view = {"code": code, "new_code": next_code, "revision": revision, "source": label,
            "needs_text": not material, "symbol": symbol, "symbols": sorted(flow.symbols),
            "models": models, "paused": flow.paused}
    return view, item


def preview(flow, code):
    return _prepare(flow, code)[0]


def regenerate(flow, code, body):
    with flow._cv:
        view, item = _prepare(flow, code)
        if body.get("revision") != view["revision"]:
            raise FlowError(409, "原始資料、模型或新代號已變更，請重新確認")
        allowed = {"revision"}
        if view["needs_text"]:
            allowed.add("text")
            item["text"] = body.get("text")
        if not view["symbol"]:
            allowed.add("symbol")
            item["symbol"] = body.get("symbol")
        if set(body) != allowed or not isinstance(item["symbol"], str) or item["symbol"] not in flow.symbols:
            raise FlowError(400, "請核對策略來源和已接入的品種")
        result = flow.import_items([item], auto_freeze=False, ruling_mode="manual")["results"][0]
        if not result["ok"]:
            raise FlowError(409, result["error"])
        new_code = result["code"]
        started = flow.start([new_code])["results"][new_code]
        return {"code": new_code, "queued": started["ok"], "error": started.get("error"),
                "paused": flow.paused}
