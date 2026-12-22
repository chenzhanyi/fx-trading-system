"""從原始想法另開一條生成任務，原策略與研究紀錄維持只讀。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import state
from .flow_support import FlowError
from .source_capture import capture_identity, original_idea_reference, prepared_archive_text, verified_source_bytes
from ..screen.v2_lineage import LineageError, default_family_id
from ..screen.v2_upgrade import regeneration_family_source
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


def _research_original(origin, text):
    return (origin.get("research_group") and origin.get("registration_commit") and not origin.get("cot_binding")
            and "\n我方自寫。研究組「" in text)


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
        if _research_original(origin, text):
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


def _expected_source(parent, task, family, data_dir, max_bytes):
    """Reconstruct the child input from the registered parent's own evidence."""
    capture = task.get("source_capture")
    if capture:
        raw = verified_source_bytes(parent, capture, data_dir)
        prepared, _ = prepared_archive_text(raw, capture, max_bytes)
        expected = capture_identity(capture)
        expected["prepared_sha256"] = hashlib.sha256(state.check_text(prepared, max_bytes).encode()).hexdigest()
        if expected["prepared_sha256"] != capture["prepared_sha256"] and not family["capture_verified"]:
            raise FlowError(409, "原稿的整理方式已改變，凍結與事前申報的 Git 紀錄無法核實原封存身分")
        return expected
    # Early imports have only their registered prepared original. An inbox
    # reimport still has to resolve exactly its registered key and fingerprint.
    origin = task.get("origin") or {}
    text = _text(parent / state.SOURCE_DIR / state.ORIGINAL_NAME, max_bytes)
    if origin.get("kind") == "收件庫" and not _research_original(origin, text):
        return {"kind": "inbox", "key": origin.get("key"), "fingerprint": origin.get("fingerprint"),
                "prepared_sha256": original_idea_reference(parent)["sha256"]}
    from ..inbox.claims import scrub
    prepared = state.check_text(scrub(text), max_bytes)
    return {"kind": "manual", "raw_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "prepared_sha256": hashlib.sha256(prepared.encode()).hexdigest()}


def _family_source(parent, hint, version, **checks):
    try:
        return regeneration_family_source(parent, hint, version, **checks)
    except LineageError as exc:
        raise FlowError(409, str(exc)) from None
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        raise FlowError(409, "無法核對家族帳本或升版理由，請檢查登記紀錄") from None


def registered_copy_source(directory, task, *, target, data_dir=None, max_bytes=None):
    """Verify an existing child, including older queued tasks. Return its canonical family source."""
    origin = task.get("origin") or {}
    if not origin.get("regeneration_source"):
        return None
    parent_code = origin.get("parent_code")
    if not isinstance(parent_code, str) or not state.CODE_RE.fullmatch(parent_code):
        raise FlowError(409, "重新生成任務缺少可核對的原策略代號")
    if target is None:
        # A later in-place upgrade is based on the child's own registered
        # freeze. It may even have been the first version of an unregistered family.
        from ..stratgen.freeze import read_freeze
        previous = (read_freeze(directory) or {}).get("current") or {}
        source = _family_source(directory, origin.get("family_id"), previous.get("version"))
    else:
        parent = directory.parent / parent_code
        source = _family_source(parent, origin.get("family_id"), origin.get("parent_version"),
                                target=target, started_at=origin.get("regeneration_started_at") or task.get("created"))
    if source is None:
        if origin.get("regeneration_started_at"):
            raise FlowError(409, "找不到重新生成時已登記的家族，請核對家族帳本")
        return None
    if target is None:
        return source
    try:
        created = datetime.fromisoformat(task["created"])
        started = datetime.fromisoformat(origin.get("regeneration_started_at") or task["created"])
        if started.replace(microsecond=0) > created or (origin.get("regeneration_started_at")
                                                        and target != f"{directory.name}:v1"):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise FlowError(409, "重新生成任務的建立時間或預定初版與事前申報不一致") from None
    parent_task = state.read(parent) or {}
    parent_capture = parent_task.get("source_capture") or {}
    capture = task.get("source_capture") or {}
    parent_ref, child_ref = original_idea_reference(parent), original_idea_reference(directory)
    if (not child_ref or not parent_ref or not isinstance(capture, dict)
            or capture.get("prepared_sha256") != child_ref["sha256"]
            or any(parent_capture[k] != capture.get(k)
                   for k in ("kind", "raw_sha256", "key", "fingerprint") if k in parent_capture)):
        raise FlowError(409, "重新生成的原稿副本或封存身分與登記來源不同，請核對原件")
    if child_ref["sha256"] != parent_ref["sha256"]:
        # A newer scrubber may produce a different safe view of exactly the
        # same archived bytes. Re-render the parent's verified archive to prove it.
        from ..data import config
        if max_bytes is None:
            from .flow import GenConfig
            max_bytes = GenConfig.from_settings(config.settings().get("gen")).upload_max_kb * 1024
        expected = _expected_source(parent, parent_task, source, data_dir or config.data_dir(), max_bytes)
        if any(capture.get(k) != v for k, v in expected.items()):
            raise FlowError(409, "重新生成的原稿副本與家族封存原件不一致")
    return source


def _prepare(flow, code):
    if not isinstance(code, str) or not state.CODE_RE.fullmatch(code):
        raise FlowError(400, "策略代號格式不對")
    label, material, task, sheet = _source(flow, code)
    source = task.get("origin") or {}
    family_hint = task.get("family_id") or source.get("family_id") or source.get("parent_family_id")
    symbol = task.get("symbol") or (sheet.info_value("品種") if sheet else None)
    tf = task.get("tf_hint") if task else (sheet.info_value("判定週期") if sheet else None)
    next_code = _next_code(flow, code)
    parent_version = sheet.version if sheet else None
    blocked, family_source, expected_source = None, None, None
    try:
        family_source = _family_source(flow.root / code, family_hint, parent_version, target=f"{next_code}:v1")
        if family_source is not None:
            expected_source = _expected_source(flow.root / code, task, family_source,
                                               flow.data_dir, flow.cfg.upload_max_kb * 1024)
    except FlowError as exc:
        blocked = exc.message
    models = {}
    for role in state.ROLES:
        provider, _, model, effort, _ = flow._execution(flow.root / next_code, role, None)
        models[role] = " ".join(x for x in (model or provider, effort) if x)
    family = family_source["family_id"] if family_source else family_hint or default_family_id(code)
    origin = {"kind": "重新生成", "parent_code": code, "parent_version": parent_version,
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
    snapshot = json.dumps([item, expected_source, blocked], sort_keys=True, ensure_ascii=False).encode()
    revision = hashlib.sha256(snapshot).hexdigest()
    view = {"code": code, "new_code": next_code, "revision": revision, "source": label,
            "needs_text": not material, "symbol": symbol, "symbols": sorted(flow.symbols),
            "models": models, "paused": flow.paused, "blocked_reason": blocked}
    return view, item, expected_source


def preview(flow, code):
    return _prepare(flow, code)[0]


def regenerate(flow, code, body):
    with flow._cv:
        view, item, expected_source = _prepare(flow, code)
        if view["blocked_reason"]:
            raise FlowError(409, view["blocked_reason"])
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
        options = {"auto_freeze": False, "ruling_mode": "manual"}
        if expected_source is not None:
            item["origin"]["regeneration_started_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            options["expected_source"] = expected_source
        imported = flow.import_items([item], **options)
        result = imported["results"][0]
        if not result["ok"]:
            raise FlowError(409, result["error"])
        new_code = result["code"]
        started = flow.start([new_code])["results"][new_code]
        return {"code": new_code, "queued": started["ok"], "error": started.get("error"),
                "paused": flow.paused}
