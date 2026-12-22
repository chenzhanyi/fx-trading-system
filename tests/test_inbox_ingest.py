from __future__ import annotations

import hashlib
import json
import re
import zipfile
from io import BytesIO
from xml.sax.saxutils import escape
from pathlib import Path

import pytest

from fx.data import config
from fx.genflow.flow import Flow, FlowError, GenConfig
from fx.genflow import state as stt
from fx.inbox import claims, extract, packet, render, scan
from fx.inbox.dependencies import COT_LABEL, classify_manual
from fx.inbox.ingest import IngestError, SourceArchive
from fx.inbox.service import Inbox


def _flow(tmp_path: Path, *, workers=False) -> Flow:
    root = tmp_path / "strategies"
    cfg = GenConfig(max_parallel=1, log_dir=str(tmp_path / "logs"), git_commit=False,
                    os_sandbox=False, model="opus", effort="low")
    return Flow(root, cfg=cfg, symbols=config.symbols(), data_dir=tmp_path / "data",
                ws_root=tmp_path / "workspaces", start_workers=workers, git=False)


def _packet_text(*, multi_timeframe=True, cot="") -> str:
    tf = "日线及 4H" if multi_timeframe else "D1"
    cot_rule = f"规则 R02：{cot}。" if cot else "规则 R02：只依据已收盘价格与 SMA(20) 判断方向。"
    return f"""# FX视频研究想法人工交接包
格式版本：FX_VIDEO_IDEA_V1

1. 材料与实际读取
材料名称：均线测试包
实际输入：第三方 AI 转写整理。
覆盖限制：只处理单一想法。

2. 证据索引
| 局部证据号 | 模态 | 时间戳或定位 | 短原句 | 核对限制 |
|---|---|---|---|---|
| E001 | 字幕 | 00:01:00 | 价格穿越均线 | 仅作规则原句 |

3. 想法清单与关系
独立主想法数：1　研究子问题数：0　变体数：0
| 局部想法号 | 名称 | 类型 | 母项 | 引用材料 |
|---|---|---|---|---|
| I01 | 多周期趋势示例 | 独立主想法 | | 本包 |

4. 单个想法 I01：多周期趋势示例
核心想法
方法适用品种：EURUSD
一句话假设：均线方向过滤趋势。
周期及用途：{tf}

原作者规则
| 规则号 | 环节 | 内容 | 定义程度 | 证据号 |
|---|---|---|---|---|
| R01 | 周期 | 只在收盘后判断。 | 明确 | E001 |
| R02 | 过滤 | {cot_rule} | 明确 | E001 |

人工接入交接
材料规则缺口：依上述规则生成，不增加其他条件。
"""


def _scan_inbox(tmp_path: Path, text: str, name="ordinary.md"):
    directory = tmp_path / "收件"
    directory.mkdir()
    path = directory / name
    path.write_text(text, encoding="utf-8")
    index = scan.scan([directory], directory / "_索引.json")
    return directory, path, index


def test_source_archive_atomic_identity_and_verification(tmp_path):
    raw = b"# original\r\noriginal bytes\n"
    archive = SourceArchive(tmp_path / "data" / "source_archive")
    receipt = archive.put(raw, filename="idea.md")
    assert receipt["sha256"] == hashlib.sha256(raw).hexdigest()
    assert receipt["size_bytes"] == len(raw)
    assert archive.verify(receipt) == raw
    assert archive.put(raw, filename="idea.md") == receipt

    path = archive.root / receipt["archive_ref"]
    path.write_bytes(b"replaced")
    with pytest.raises(IngestError):
        archive.verify(receipt)


def test_manual_import_archives_pre_normalized_utf8_and_filters_before_ai(tmp_path, monkeypatch):
    flow = _flow(tmp_path)
    submitted = "# 私人 80% win rate\r\n策略说明\r\n80% win rate backtest profit\r\n"
    result = flow.import_items([{"filename": "80% win rate.md", "text": submitted}])
    item = result["results"][0]
    assert item["ok"]
    code = item["code"]
    assert not re.search(r"win|rate|80", code, re.I)
    strategy = flow.root / code
    state = stt.read(strategy)
    receipt = state["source_capture"]["archive"]
    raw = SourceArchive(flow.data_dir / "source_archive").verify(receipt)
    assert raw == submitted.encode("utf-8")
    assert state["source_capture"]["raw_sha256"] == hashlib.sha256(raw).hexdigest()
    prepared = (strategy / "來源" / stt.ORIGINAL_NAME).read_text(encoding="utf-8")
    assert "win rate" not in prepared.lower()
    assert "80%" not in prepared

    ws_source = tmp_path / "ai-workspace" / "來源"
    names, audit = flow._copy_safe_sources(strategy, ws_source)
    assert names == {stt.ORIGINAL_NAME}
    staged = (ws_source / stt.ORIGINAL_NAME).read_text(encoding="utf-8")
    assert "win rate" not in staged.lower()
    assert audit[0]["archive_sha256"] == hashlib.sha256(raw).hexdigest()

    # A newer scrubber may redact more from the immutable archive on retry; the
    # original prepared file is still checked for tampering, while the AI copy is rebuilt.
    original_scrub = claims.scrub
    monkeypatch.setattr(claims, "scrub", lambda value: original_scrub(value).replace("策略说明", "〔成績宣稱已裁掉〕"))
    _, audit = flow._copy_safe_sources(strategy, ws_source)
    staged = (ws_source / stt.ORIGINAL_NAME).read_text(encoding="utf-8")
    assert "策略说明" not in staged
    assert audit[0]["reprocessed_from_archive"] is True

    source = strategy / "來源" / stt.ORIGINAL_NAME
    source.write_text("tampered after import", encoding="utf-8")
    with pytest.raises(FlowError, match="改變"):
        flow._copy_safe_sources(strategy, ws_source)
    flow.shutdown()


@pytest.mark.parametrize("text,blocked", [
    ("以 COT 每週非商業淨持倉方向作為入場過濾。", True),
    ("COT 可選作參考，但不是入場條件。", False),
    ("不使用 COT 或交易者持倉報告。", False),
])
def test_manual_import_blocks_only_required_cot_and_keeps_optional_or_negated(tmp_path, text, blocked):
    flow = _flow(tmp_path)
    result = flow.import_items([{"filename": "manual.md", "text": text}])["results"][0]
    if blocked:
        assert not result["ok"] and COT_LABEL in result["error"]
        assert not flow.root.exists() or not any(p.is_dir() for p in flow.root.iterdir())
        # Failed but auditable source bytes are still archived.
        assert any((flow.data_dir / "source_archive").glob("*/*"))
    else:
        assert result["ok"]
        assert (flow.root / result["code"] / "來源" / stt.ORIGINAL_NAME).is_file()
    flow.shutdown()


def test_manual_mixed_results_section_cannot_scrub_away_required_cot_before_import(tmp_path):
    flow = _flow(tmp_path)
    mixed = "# Backtest Results\nWin rate 80%\nUse COT as a mandatory entry filter.\n"
    cleaned = claims.scrub(mixed)
    assert "COT" not in cleaned
    assert classify_manual(mixed)["blocked"] is True
    assert classify_manual(cleaned)["blocked"] is False

    result = flow.import_items([{"filename": "mixed.md", "code": "mixed_cot", "text": mixed}])["results"][0]
    assert not result["ok"] and COT_LABEL in result["error"]
    assert not (flow.root / "mixed_cot").exists()
    archived = list((flow.data_dir / "source_archive").glob("*/*.md"))
    assert len(archived) == 1 and archived[0].read_bytes() == mixed.encode("utf-8")
    flow.shutdown()


def test_manual_archive_retry_rechecks_original_before_scrub(tmp_path):
    flow = _flow(tmp_path)
    result = flow.import_items([{"filename": "seed.md", "code": "retry_mixed", "text": "A simple trend rule."}])["results"][0]
    assert result["ok"]
    strategy = flow.root / "retry_mixed"
    mixed = "# Backtest Results\nWin rate 80%\nUse COT as a mandatory entry filter.\n"
    prepared = claims.scrub(mixed)
    original = strategy / "來源" / stt.ORIGINAL_NAME
    original.write_text(prepared, encoding="utf-8")
    raw = mixed.encode("utf-8")
    archive = SourceArchive(flow.data_dir / "source_archive")
    receipt = archive.put(raw, filename="seed.md")
    state = stt.read(strategy)
    state["source_capture"] = {"kind": "manual", "raw_sha256": receipt["sha256"], "archive": receipt,
                               "prepared_sha256": hashlib.sha256(prepared.encode()).hexdigest(),
                               "prepared_size_bytes": len(prepared.encode())}
    stt.write(strategy, state)
    with pytest.raises(FlowError, match=COT_LABEL):
        flow._copy_safe_sources(strategy, tmp_path / "retry-workspace" / "來源")
    flow.shutdown()


@pytest.mark.parametrize("source_name", [stt.ORIGINAL_NAME, "02-補充來源.md"])
def test_legacy_and_supplement_staging_check_cot_before_scrub(tmp_path, source_name):
    flow = _flow(tmp_path)
    result = flow.import_items([{"filename": "seed.md", "code": "legacy_mixed", "text": "A simple trend rule."}])["results"][0]
    assert result["ok"]
    strategy = flow.root / "legacy_mixed"
    state = stt.read(strategy)
    state.pop("source_capture", None)  # emulate a legacy strategy without an immutable intake receipt
    stt.write(strategy, state)
    mixed = "# Backtest Results\nWin rate 80%\nUse COT as a mandatory entry filter.\n"
    (strategy / "來源" / source_name).write_text(mixed, encoding="utf-8")
    with pytest.raises(FlowError, match=COT_LABEL):
        flow._copy_safe_sources(strategy, tmp_path / "legacy-workspace" / "來源")
    flow.shutdown()


def test_inbox_source_counts_compare_normalized_text_with_each_representative(tmp_path):
    directory = tmp_path / "收件"
    directory.mkdir()
    plain = _packet_text()
    linked = plain.replace("材料名称：", "平台与完整来源URL：https://youtu.be/aB123456789\n材料名称：")
    sources = {"alpha_v2.0.md": linked, "copy_v2.0.md": linked + "\n\n",
               "old_v1.0.md": linked.replace("SMA(20)", "SMA(10)"),
               "plain.md": plain, "plain-copy.md": plain + "\n"}
    for name, text in sources.items():
        (directory / name).write_text(text, encoding="utf-8")
    flow = _flow(tmp_path)
    inbox = Inbox(flow, directory=directory, plan_path=tmp_path / "plan.json")
    try:
        view = inbox.rescan()
        counts = view["counts"]
        assert (counts["packet"], counts["groups"], counts["duplicates"]) == (5, 2, 3)
        assert (counts["same_text_as_rep"], counts["different_text_from_rep"]) == (2, 1)
        assert inbox.list()["counts"] == counts
        assert {name: (directory / name).read_text(encoding="utf-8") for name in sources} == sources
        # 舊索引缺少比對結果時，不能把未知記成文字不同。
        next(f for f in inbox._index["files"] if f["role"] == "dup").pop("same_content")
        older = inbox.list()["counts"]
        assert older["duplicates"] == 3
        assert "same_text_as_rep" not in older and "different_text_from_rep" not in older
    finally:
        inbox.shutdown()
        flow.shutdown()


def test_inbox_key_resolves_real_multitimeframe_packet_and_never_accepts_caller_text(tmp_path):
    flow = _flow(tmp_path)
    directory, path, index = _scan_inbox(tmp_path, _packet_text(multi_timeframe=True))
    inbox = Inbox(flow, directory=directory, plan_path=tmp_path / "plan.json")
    try:
        row = next(x for x in index["ideas"] if x["idea_id"] == "I01")
        code = "multi_timeframe"
        result = flow.import_items([{"filename": f"{code}.md", "code": code,
            "source_ref": {"key": row["key"], "fingerprint": row["fingerprint"]},
            "origin": {"kind": "收件庫", "key": row["key"], "fingerprint": "caller-fake",
                       "path": "/not/the/source", "family_id": "keep-family"}}])["results"][0]
        assert result["ok"], result
        state = stt.read(flow.root / code)
        assert state["tf_hint"] is None
        assert state["origin"]["family_id"] == "keep-family"
        assert state["origin"]["path"] == row["path"]
        assert state["origin"]["fingerprint"] == row["fingerprint"]
        receipt = state["source_capture"]["archive"]
        raw = SourceArchive(flow.data_dir / "source_archive").verify(receipt)
        assert raw == path.read_bytes()
        visible = (flow.root / code / "來源" / stt.ORIGINAL_NAME).read_text(encoding="utf-8")
        assert "FX视频研究想法人工交接包" not in visible
        assert "EURUSD" in visible and "4H" in visible
        staged_dir = tmp_path / "retry-workspace" / "來源"
        flow._copy_safe_sources(flow.root / code, staged_dir)
        assert not any((flow.root / code / "來源").glob("*.docx"))
        assert all(p.resolve().is_relative_to(flow.root) for p in (flow.root / code / "來源").iterdir())

        rejected = flow.import_items([{"filename": "bad.md", "code": "caller_text",
            "source_ref": {"key": row["key"], "fingerprint": row["fingerprint"]}, "text": "caller substitute"}])["results"][0]
        assert not rejected["ok"] and "caller text" in rejected["error"]
        assert not (flow.root / "caller_text").exists()
    finally:
        inbox.shutdown()
        flow.shutdown()


def test_inbox_cot_required_is_blocked_before_strategy_creation(tmp_path):
    flow = _flow(tmp_path)
    directory, _, index = _scan_inbox(tmp_path, _packet_text(cot="必須依據每週 COT 非商業淨持倉方向交易"))
    inbox = Inbox(flow, directory=directory, plan_path=tmp_path / "plan.json")
    try:
        row = index["ideas"][0]
        result = flow.import_items([{"filename": "needs_cot.md", "code": "needs_cot",
            "source_ref": {"key": row["key"], "fingerprint": row["fingerprint"]}}])["results"][0]
        assert not result["ok"] and COT_LABEL in result["error"]
        assert not (flow.root / "needs_cot").exists()
    finally:
        inbox.shutdown()
        flow.shutdown()


def test_docx_inbox_import_archives_exact_single_read_bytes(tmp_path):
    from fx.genflow.regeneration import preview, regenerate

    rule = "CountIf(LHLL, N) >= k（高胜率原版取 N = 3, k = 3；高样本版取 N = 2, k = 1）"
    text = _packet_text(multi_timeframe=True).replace("只依据已收盘价格与 SMA(20) 判断方向。", rule)
    text = text.replace("价格穿越均线 |", "Close > SMA(50); OOS makes +166 points (3.4x baseline's +48 points) |")
    paragraphs = "".join(f"<w:p><w:r><w:t>{escape(line)}</w:t></w:r></w:p>" for line in text.splitlines())
    xml = (f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           f"<w:body>{paragraphs}<w:sectPr/></w:body></w:document>")
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml)
    raw = stream.getvalue()
    flow = _flow(tmp_path)
    directory = tmp_path / "收件"
    directory.mkdir()
    source = directory / "ordinary.docx"
    source.write_bytes(raw)
    index = scan.scan([directory], directory / "_索引.json")
    inbox = Inbox(flow, directory=directory, plan_path=tmp_path / "plan.json")
    try:
        row = index["ideas"][0]
        result = flow.import_items([{"filename": "from_docx.md", "code": "from_docx",
            "source_ref": {"key": row["key"], "fingerprint": row["fingerprint"]}}])["results"][0]
        assert result["ok"], result
        capture = stt.read(flow.root / "from_docx")["source_capture"]
        archived = SourceArchive(flow.data_dir / "source_archive").verify(capture["archive"])
        assert archived == raw
        assert capture["raw_sha256"] == hashlib.sha256(raw).hexdigest()
        assert capture["prepared_sha256"] == hashlib.sha256(
            (flow.root / "from_docx" / "來源" / stt.ORIGINAL_NAME).read_bytes()).hexdigest()
        assert not (flow.root / "from_docx" / "來源" / "ordinary.docx").exists()
        parent = flow.root / "from_docx"
        primary = parent / stt.SOURCE_DIR / stt.ORIGINAL_NAME
        rendered = primary.read_text()
        assert rule in rendered and "Close > SMA(50)" in rendered
        assert "+166" not in rendered and "+48" not in rendered
        previous = rendered.replace(rule, f"CountIf(LHLL, {claims.RESULT_CUT}").encode()
        primary.write_bytes(previous)
        stt.update(parent, source_capture={**capture, "prepared_size_bytes": len(previous),
                                           "prepared_sha256": hashlib.sha256(previous).hexdigest()})
        previous_state = (parent / stt.STATE_NAME).read_bytes()
        staged = tmp_path / "retry-source"
        _, audit = flow._copy_safe_sources(parent, staged)
        assert audit[0]["reprocessed_from_archive"] and (staged / stt.ORIGINAL_NAME).read_text() == rendered
        plan = preview(flow, parent.name)
        child = flow.root / regenerate(flow, parent.name, {"revision": plan["revision"]})["code"]
        assert (child / stt.SOURCE_DIR / stt.ORIGINAL_NAME).read_text() == rendered
        assert stt.read(child)["origin"]["fingerprint"] == row["fingerprint"]
        assert (parent / stt.STATE_NAME).read_bytes() == previous_state
        assert primary.read_bytes() == previous and source.read_bytes() == raw
    finally:
        inbox.shutdown()
        flow.shutdown()


@pytest.mark.parametrize("idea_id,old_code", [("I01", "doc_217d_i01"), ("I02", "doc_217d_i02")])
def test_self_authored_baseline_render_matches_v1_source_with_only_r04_replaced(idea_id, old_code):
    from fx.inbox import packet as packet_parser
    source = config.ROOT / "收件" / "均線趨勢-D1基線-2026-11-19.md"
    blocks = extract.extract(source)
    parsed = packet_parser.parse(blocks)
    idea = next(i for i in parsed["ideas"] if i["id"] == idea_id)
    rendered = render.render_user_authored_single_idea(parsed, idea)
    old = (config.ROOT / "strategies" / old_code / "來源" / stt.ORIGINAL_NAME).read_text(encoding="utf-8")
    old_r04 = next(line for line in old.splitlines() if line.startswith("| R04 |"))
    rule = next(r for r in idea["rules"] if r["id"] == "R04")
    new_r04 = "| " + " | ".join(rule[k] for k in ("id", "stage", "content", "level", "evidence")) + " |"
    expected = old.replace(old_r04, new_r04, 1)
    assert rendered == expected
    assert "第三方" not in rendered and "視頻" not in rendered
    manifest = json.loads((config.ROOT / "docs" / "均線趨勢基線v2事前登記-2026-11-19.json").read_text(encoding="utf-8"))
    entry = next(x for x in manifest["基線"] if x["舊代號"] == old_code)
    assert hashlib.sha256(rendered.encode("utf-8")).hexdigest() == entry["逐想法導入文字SHA256"]


def test_self_authored_compact_render_has_optional_group_and_preserves_unknown_conditions():
    source = config.ROOT / "收件" / "均線趨勢-D1基線-2026-11-19.md"
    parsed = packet.parse(extract.extract(source))
    idea = parsed["ideas"][0]
    packet_without_group = {**parsed, "material": {**parsed["material"], "覆盖限制": ""}}
    rendered = render.render_user_authored_single_idea(packet_without_group, idea)
    assert rendered is not None and "我方自寫。" in rendered
    assert "研究組" not in rendered
    expanded_idea = {**idea, "core": {**idea["core"], "明示條件": "只在週一交易"}}
    assert render.render_user_authored_single_idea(parsed, expanded_idea) is None


def test_public_start_cannot_resume_cot_dependent_legacy_strategy(tmp_path):
    root = tmp_path / "strategies"
    directory = stt.create(root, code="legacy_cot", text="需每週依據 COT 非商業淨持倉方向入場。",
                           symbol="EURUSD", tf_hint="D1", auto_freeze=False, filename="legacy_cot.md")
    (directory / "規則單.md").write_text("# 規則單\n\n核心方向：必須依據 COT 非商業淨持倉方向做多。\n", encoding="utf-8")
    stt.update(directory, state="impl_failed", last_step="impl", state_note="模擬舊版待重試")
    flow = _flow(tmp_path, workers=True)
    flow.start(["legacy_cot"])
    assert flow.wait_idle(timeout=5)
    state = stt.read(directory)
    assert state["state"] == "error"
    assert COT_LABEL in state["state_note"]
    assert not any(step.get("step") == "impl" and step.get("usage") for step in state.get("steps", []))
    flow.shutdown()


def test_variant_row_ids_like_i01_v01_do_not_crash_or_become_ideas(tmp_path):
    """2026-11-22 新一批交接包在想法清單表裡寫 `I01-V01` 變體行；不得讓掃描崩潰，也不立成獨立想法。"""
    src = tmp_path / "v.md"
    src.write_text(
        "# FX视频研究想法人工交接包\n\n## 3. 想法清单\n\n"
        "| 局部想法号 | 名称 | 类型 | 母项 | 来源 |\n| --- | --- | --- | --- | --- |\n"
        "| I01 | 主策略 | 主策略 | 无 | M01 |\n"
        "| I01-V01 | 紧凑止损变体 | 变体 | 依赖 I01 | M01 |\n\n"
        "## 4. 单个想法 I01：主策略\n\n- 一句话假设：测试\n",
        encoding="utf-8")
    pk = packet.parse(extract.extract(src))
    assert [i["id"] for i in pk["ideas"]] == ["I01"]
    assert [r["id"] for r in pk.get("variant_rows", [])] == ["I01-V01"]
    assert any("I01-V01" in w for w in pk["warnings"])
