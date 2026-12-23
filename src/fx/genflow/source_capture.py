"""Verify and prepare archived generation inputs for intake, model staging and lineage checks."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import state as stt
from .flow_support import FlowError


def _manual_cot_gate(*views):
    """Fail closed if either original manual text or its scrubbed view needs COT."""
    from ..inbox.dependencies import classify_manual

    results = [classify_manual(str(view or "")) for view in views]
    return next((result for result in results if result.get("blocked") is True), results[-1] if results else {})


def _json_canon(value):
    """以 JSON 正規形式比較（狀態檔讀回後 tuple 變 list，鍵序不同）；內容任何差異仍判不同。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def original_idea_reference(directory: Path) -> dict | None:
    from ..data.config import ROOT
    from ..stratgen.sheet import file_sha256

    path = directory / stt.SOURCE_DIR / stt.ORIGINAL_NAME
    if directory.is_symlink() or path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        return None
    resolved = path.resolve()
    try:
        uri = resolved.relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        uri = resolved.as_uri()
    return {"uri": f"original-idea:{uri}", "sha256": file_sha256(path)}


def capture_identity(capture):
    """Fields tying an archived input and its selected idea to its prepared copy."""
    if not isinstance(capture, dict) or capture.get("kind") not in ("manual", "inbox"):
        return None
    return {k: capture.get(k) for k in ("kind", "raw_sha256", "prepared_sha256", "key", "fingerprint")
            if k in capture}


def verified_source_bytes(d: Path, capture: dict, data_dir: Path) -> bytes:
    """Verify the archive and the exact prepared copy registered at import."""
    from ..inbox.ingest import IngestError, SourceArchive

    try:
        raw = SourceArchive(data_dir / "source_archive").verify(capture.get("archive"))
    except IngestError as exc:
        raise FlowError(409, f"原始來源封存驗證失敗：{exc}") from None
    digest = hashlib.sha256(raw).hexdigest()
    if (digest != capture.get("raw_sha256")
            or capture.get("received_utf8_sha256", digest) != digest):
        raise FlowError(409, "原始來源封存摘要不一致，請核對原件")
    primary = d / stt.SOURCE_DIR / stt.ORIGINAL_NAME
    if primary.parent.is_symlink() or primary.is_symlink() or not primary.is_file():
        raise FlowError(409, "原始來源的安全副本不存在，請核對原件")
    try:
        if primary.stat().st_size != capture.get("prepared_size_bytes"):
            raise FlowError(409, "已準備來源在導入後改變，請核對原件")
        current = primary.read_bytes()
    except OSError:
        raise FlowError(409, "讀取已準備來源失敗，請核對原件") from None
    if (len(current) != capture.get("prepared_size_bytes") or
            hashlib.sha256(current).hexdigest() != capture.get("prepared_sha256")):
        raise FlowError(409, "已準備來源在導入後改變，請核對原件")
    return raw


def prepared_archive_text(raw: bytes, capture: dict, max_bytes: int) -> tuple[str, bool]:
    """Prepare the current one-idea text and verify any COT authorization from the archived bytes."""
    from ..inbox.claims import scrub
    from ..inbox.dependencies import COT_LABEL

    receipt = capture.get("archive")
    if capture.get("kind") == "manual":
        try:
            raw_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise FlowError(409, "手動來源封存不是 UTF-8，已阻止重試") from None
        expected = stt.check_text(scrub(raw_text), max_bytes)
        cot = _manual_cot_gate(raw_text, expected)
        if cot.get("blocked") is True:
            raise FlowError(422, f"{cot.get('label') or COT_LABEL}：{cot.get('reason')}")
        return expected, False
    if capture.get("kind") == "inbox":
        from ..inbox import dependencies, extract, packet, render, scan
        source_ref = {"key": capture.get("key"), "fingerprint": capture.get("fingerprint")}
        group, idea_id = str(source_ref["key"]).rsplit(":", 1)
        blocks = extract.extract_bytes(raw, receipt.get("suffix"))
        parsed_text = extract.blocks_to_text(blocks)
        parsed_sha = hashlib.sha256(parsed_text.encode("utf-8")).hexdigest()
        if parsed_sha != capture.get("normalized_sha256"):
            raise FlowError(409, "收件原件與封存解析摘要不一致，已阻止重試")
        if "repair" in receipt:
            from ..inbox.repair_source import replay
            try:
                _, parsed = replay(raw, blocks, receipt["repair"])
            except (ValueError, extract.ExtractError):
                raise FlowError(409, "整理記錄與封存原稿不符，請重新核對收件") from None
        else:
            parsed = packet.parse(blocks)
        video_id, _ = scan.file_video_id(Path(receipt.get("filename") or ""), parsed)
        if (video_id or f"doc-{parsed_sha[:10]}") != group:
            raise FlowError(409, "封存原件的 inbox key 不一致，已阻止重試")
        ideas = [idea for idea in parsed.get("ideas", []) if idea.get("id") == idea_id]
        if len(ideas) != 1 or scan.idea_fingerprint(parsed, ideas[0]) != capture.get("fingerprint"):
            raise FlowError(409, "封存原件的想法 fingerprint 不一致，已阻止重試")
        cot = dependencies.classify_idea(ideas[0], parsed)
        cot_required = cot.get("label") == COT_LABEL
        if cot.get("blocked") is True:
            from ..inbox import cot_eligibility
            try:
                cot = cot_eligibility.apply_dependency(cot, key=source_ref["key"],
                    fingerprint=capture.get("fingerprint"), idea=ideas[0], packet=parsed,
                    manifest=cot_eligibility.load_manifest())
            except cot_eligibility.CotEligibilityError:
                pass
        from ..inbox.service import Inbox
        cot = Inbox._retail_gate(cot, ideas[0], parsed, required=cot_required)
        if cot.get("blocked") is True:
            raise FlowError(422, f"{cot.get('label') or COT_LABEL}：{cot.get('reason')}")
        if _json_canon(cot.get("cot_binding")) != _json_canon(capture.get("cot_binding")):   # 存檔後 tuple→list，內容須逐字相同
            raise FlowError(409, "收件來源的 COT 授權綁定已變更，已阻止重試")
        cot_verified_primary = cot.get("cot_binding") is not None
        expected = None
        if parsed.get("material", {}).get("实际输入") == "我方自寫的策略測試說明。":
            expected = render.render_user_authored_single_idea(parsed, ideas[0])
        if expected is None:
            expected = render.render_source(parsed, ideas[0], video_id=video_id,
                url=f"https://www.youtube.com/watch?v={video_id}" if video_id else None,
                version=capture.get("version"), fingerprint=capture.get("fingerprint"),
                source_path="", preserve_pipes="repair" in receipt)
        expected = scrub(expected)
        return expected, cot_verified_primary
    raise FlowError(409, "未知原始來源類型，已阻止重試")
