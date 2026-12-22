"""收件庫只把結構已核對的個別想法交給生成。測試使用臨時收件和離線生成服務。"""
import json

import pytest

from fx.inbox import extract, packet, scan
from fx.inbox.drop import DropIntake
from fx.inbox.plan import PlanError
from fx.inbox.service import Inbox
from test_inbox_ingest import _flow, _packet_text


def _bundle():
    text = """# FX视频研究想法人工交接包
1.1. 1. 材料与实际读取
平台与完整来源URL：https://youtu.be/aB123456789
视频标题：組合材料
1.3. 3. 想法清单与关系
独立主想法数：3  研究子问题数：1  变体数：2
| 局部想法号 | 名称 | 类型 | 母项及依赖 | 材料 |
| I01 | 第一 | 独立主想法 | 无 | E01 |
| I01-V01 | 變體甲 | 变体 | 依赖 I01 | E01 |
| I02 | 第二 | 独立主想法 | 与 I01 均衡互补 | E02 |
| I03 | 第三 | 独立主想法 | 与 I01、I02 互补 | E03 |
| I03-V01 | 變體乙 | 变体 | 依赖 I03 | E03 |
| Q_SUB01 | 退出 | 研究子问题 | 关联全包 | E03 |
"""
    for number, heading in enumerate(("1.4. 4.", "5.", "6、"), 1):
        text += f"""{heading} 单个想法 I0{number}：策略{number}
核心想法
一句话假设：假設{number}
方法适用品种：USD/JPY
原作者规则
| 规则号 | 环节 | 原作者内容 | 定义程度 | 证据号 |
"""
        text += "".join(f"| R0{n} | 條件 | SOURCE{number}-{n} | 明确 | E0{number} |\n" for n in range(1, 8))
    return text + """未定义、歧义与冲突
| 问题号 | 涉及规则 | 缺口 | 影响 | 建议 |
| Q01 | I01（R03） | 問題甲 | 定義 | 重查 |
模型补充假设
| 假设号 | 研究方向 | 区别 | 代价 | 状态 |
| H01 | I01、I02 跨策略組合 | 全包 | 未核實 | 待定 |
人工接入交接
整理建议：交接 I01、I02、I03
7. 整包人工交接摘要
材料与想法计数：I01、I02、I03
"""


@pytest.fixture
def inbox(tmp_path):
    folder = tmp_path / "收件"
    folder.mkdir()
    flow = _flow(tmp_path)
    service = Inbox(flow, directory=folder, plan_path=tmp_path / "plan.json")
    service.plan.shutdown()
    try:
        yield service
    finally:
        service.shutdown()
        flow.shutdown()


@pytest.mark.parametrize("sub_id", ["Q_SUB01", "I01-Q01", "S01"])
def test_structured_bundle_scopes_each_rule_and_counts_inline_rows_once(inbox, sub_id):
    (inbox.directory / "bundle.md").write_text(_bundle().replace("Q_SUB01", sub_id), encoding="utf-8")
    rows = inbox.rescan()["ideas"]
    assert len(rows) == 3
    for n, row in enumerate(rows, 1):
        assert row["complete"] and row["sampling_eligible"] and row["generation_eligible"]
        key = row["key"]
        detail = inbox.detail(key)
        assert detail["missing"] == []
        check = detail["source_check"]
        assert check["rule_count"] == 7 and check["shared"]
        assert check["instruments"] == ["USDJPY"]
        assert [(i["declared"], i["parsed"]) for i in check["counts"]] == [(3, 3), (1, 1), (2, 2)]
        assert check["description"] == f"假設{n}"
        item = inbox._idea(key)[1]
        generated = inbox.resolve_source({"key": key, "fingerprint": item["fingerprint"]})
        for text in (detail["preview"], generated["text"]):
            assert text.count("SOURCE") == 7 and text.count(f"SOURCE{n}-") == 7
            assert ("問題甲" in text) == (n == 1)
            assert "跨策略組合" not in text and "附：母項" not in text
        assert bool(inbox.source(key)["text"])


@pytest.mark.parametrize(("old", "replacement", "reason"), [
    ("研究子问题数：1  变体数：2", "研究子问题数：0  变体数：3", "數量不符"),
    ("5. 单个想法 I02", "5. 单个想法 I01", "正文編號重複"),
    ("5. 单个想法 I02", "5. 单个想法 I01-V01", "無法確認想法編號"),
    ("| R02 |", "| R01 |", "規則編號重複"),
    ("| 明确 | E01", "| Close - Open | E01", "定義程度欄"),
    ("| I01-V01 |", "| I99-V01 |", "找不到對應主項"),
])
def test_inconsistent_source_is_visible_but_never_sent(inbox, old, replacement, reason):
    (inbox.directory / "bad.md").write_text(_bundle().replace(old, replacement, 1), encoding="utf-8")
    rows = inbox.rescan()["ideas"]
    assert len({i["key"] for i in rows}) == len(rows)
    row = next(i for i in rows if reason in i["review_reason"])
    key = row["key"]
    assert not row["sampling_eligible"] and not row["generation_eligible"]
    assert inbox.detail(key)["review_reason"] == row["review_reason"]
    with pytest.raises(PlanError, match="原稿待核實") as rejected:
        inbox.create([key], {})
    assert rejected.value.status == 409 and inbox.plan.status()["plan"] is None
    assert inbox.plan.enqueue([key])["blocked"] == [key]
    item = {"key": key, "status": "pending"}
    assert inbox.plan._dispatch_source(item) is None
    assert item["dispatch_blocked"] and item["status"] == "waiting"
    ref = {"key": key, "fingerprint": inbox._idea(key)[1]["fingerprint"]}
    with pytest.raises(PlanError, match="原稿待核實"):
        inbox.resolve_source(ref)
    assert not inbox.store.read()["ideas"]


def test_drop_excludes_incomplete_body_and_exposes_empty_source(inbox, tmp_path):
    intake = DropIntake(inbox, tmp_path / "投遞", log_path=tmp_path / "log.jsonl",
                        start_thread=False, clock=lambda: 2_000_000_000, settle_s=1)
    before = _packet_text()
    (intake.drop_dir / "missing.md").write_text(before.split("4. 单个想法")[0], encoding="utf-8")
    (intake.drop_dir / "empty.md").write_text(before.split("变体数：")[0], encoding="utf-8")
    intake.process_once()
    assert not intake.process_once()["planned"]
    listing = inbox.list()
    assert len(listing["unparsed_sources"]) == 1
    assert listing["unparsed_sources"][0]["path"].endswith("empty.md")
    assert "正文" in listing["ideas"][0]["review_reason"]
    assert inbox.plan.status()["plan"] is None


def test_old_cached_bodies_are_reparsed_before_first_read_and_reused_after_upgrade(tmp_path):
    directory = tmp_path / "收件"
    directory.mkdir()
    (directory / "bundle.md").write_text(_bundle(), encoding="utf-8")
    stale = scan.scan([directory])
    stale.pop("parser_version")
    stale["ideas"] = []
    stale["packets"][stale["files"][0]["sha"]]["ideas"] = []
    index_path = directory / "_索引.json"
    index_path.write_text(json.dumps(stale), encoding="utf-8")
    flow = _flow(tmp_path)
    service = Inbox(flow, directory=directory, plan_path=tmp_path / "plan.json")
    try:
        assert len(service.list()["ideas"]) == 3
        assert scan.read_index(index_path)["parser_version"] == scan.PARSER_VERSION
        assert service.rescan()["counts"]["reused"] == 1
    finally:
        service.shutdown()
        flow.shutdown()


def test_proper_parent_rules_are_retained_and_explicitly_labelled():
    from fx.inbox.render import parent_ids

    sample = _bundle().replace("与 I01 均衡互补", "依赖 I01")
    pk = packet.parse(extract.extract_bytes(sample.encode(), ".md"))
    assert parent_ids(pk["ideas"][1], pk) == ["I01"]
    assert parent_ids(pk["ideas"][2], pk) == []
