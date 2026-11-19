import json

from fx.inbox import dependencies, scan
from fx.inbox.plan import PlanError, PlanManager
from fx.inbox.service import Inbox


def _idea(name="EMA trend", *, parent="", core=None, rules=None, handoff=None):
    return {"id": "I01", "name": name, "type": "main", "parent": parent,
            "core": core or {}, "rules": rules or [], "questions": [], "handoff": handoff or {}}


def test_manual_required_cot_aliases_are_blocked():
    for text in (
        "Entry requires CFTC non-commercial net positioning to align with trend.",
        "只有交易者持倉報告的非商業淨持倉同向時才做多。",
        "COT發布時間之後，需以非商業淨持倉作方向過濾。",
        "週五公布 CFTC 報告後才能開倉。",
        "Wait until the COT report is released before establishing a position.",
        "COT 僅是可選比較資料；然而 CFTC 非商業淨持倉必須作 EUR/USD 方向過濾。",
    ):
        result = dependencies.classify_manual(text)
        assert result["blocked"] is True
        assert result["label"] == "需外部數據（COT），暫不可生成"


def test_manual_market_facts_optional_and_negated_cot_do_not_block():
    texts = (
        "本期歐元 COT 淨多由 139k 增至 165k。",
        "COT is an optional comparison only; price rules drive entry.",
        "策略不用 COT，方向只由週線收盤判定。",
        "Do not use COT for entry; it is shown only as background.",
        "COT 可選作對照，但必須按照價格突破方向入場。",
    )
    assert all(not dependencies.classify_manual(text)["blocked"] for text in texts)


def test_idea_inherits_required_parent_but_not_sibling_or_packet_market_facts():
    child = _idea("child", parent="I02", core={"逻辑": "等價格回踩"})
    cot_parent = {"id": "I02", "name": "Parent", "parent": "", "core": {},
                  "rules": [{"id": "R01", "stage": "方向過濾", "content": "根據 COT 非商業淨持倉同向才交易"}],
                  "handoff": {}, "questions": []}
    sibling = {"id": "I03", "name": "sibling", "parent": "", "core": {},
               "rules": [{"id": "R01", "stage": "資料", "content": "本期歐元 COT 淨多由 139k 增至 165k"}],
               "handoff": {}, "questions": []}
    packet = {"ideas": [child, cot_parent, sibling], "evidence": [],
              "material": {"视频标题": "COT market update"}}
    result = dependencies.classify_idea(child, packet)
    assert result["blocked"] is True
    assert "母項" in result["evidence"][0]["source"]

    price_only = _idea("price only", core={"逻辑": "Use price confirmation for entry"})
    result = dependencies.classify_idea(price_only, packet)
    assert result["blocked"] is False

    market_fact = _idea("market fact", core={"summary": "本期歐元 COT 淨多由 139k 增至 165k。"},
                        rules=[{"id": "R01", "stage": "背景", "content": "COT positions rose this week."}])
    assert dependencies.classify_idea(market_fact, {"ideas": [market_fact], "evidence": []})["blocked"] is False


def test_idea_optional_and_explicitly_unused_cot_are_allowed():
    optional = _idea("optional", core={"逻辑": "COT 可選作對照"},
                     rules=[{"id": "R01", "stage": "方向", "content": "COT is optional comparison"}])
    unused = _idea("unused", core={"逻辑": "不使用 COT，交易只看價格"},
                    rules=[{"id": "R01", "stage": "方向", "content": "COT 不作為交易條件"}])
    for idea in (optional, unused):
        assert not dependencies.classify_idea(idea, {"ideas": [idea], "evidence": []})["blocked"]

    handoff_only = _idea("price EA", core={"logic": "Price-only breakout"},
                         rules=[{"id": "R01", "stage": "entry", "content": "Buy stop above swing high"}],
                         handoff={"FX能力與數據條件": "COT 是另一套主觀策略的相關性比較對象"})
    assert not dependencies.classify_idea(handoff_only, {"ideas": [handoff_only], "evidence": []})["blocked"]


def test_old_v3_index_is_upgraded_in_place(tmp_path):
    idea = _idea("COT filter", core={"逻辑": "COT 必須同向才入場"})
    packet = {"ideas": [idea], "evidence": []}
    path = tmp_path / "_索引.json"
    old = {"version": 3, "counts": {"ideas": 1}, "packets": {"abc": packet},
           "ideas": [{"key": "yt_abcdefghijk:I01", "sha": "abc", "idea_id": "I01"}]}
    path.write_text(json.dumps(old), encoding="utf-8")
    upgraded = scan.read_index(path)
    assert upgraded["ideas"][0]["blocked"] is True
    assert upgraded["ideas"][0]["generation_eligible"] is False
    assert upgraded["counts"]["ideas_cot_blocked"] == 1
    assert json.loads(path.read_text(encoding="utf-8"))["ideas"][0]["dependency"]["label"] == dependencies.COT_LABEL


class _Flow:
    class cfg:
        max_parallel = 1

    paused = False
    root = None
    provider = "test"

    def __init__(self):
        self.started = []

    def start(self, codes):
        self.started.extend(codes)
        return {"results": {code: {"ok": True} for code in codes}}


class _Store:
    def read(self):
        return {"ideas": {}}


def test_plan_rejects_blocked_selection_and_blocked_retry(tmp_path):
    flow = _Flow()
    plan_path = tmp_path / "plan.json"

    def source(key):
        blocked = key == "cot-key"
        return {"text": "COT required for entry" if blocked else "Price-only rules",
                "dependency": {"blocked": blocked, "label": dependencies.COT_LABEL if blocked else None,
                               "reason": "required" if blocked else "price-only"}}

    manager = PlanManager(flow, _Store(), plan_path, source,
                          start_thread=False)
    manager.check_settings = lambda settings, n: {"max_items": 1}
    try:
        try:
            # The blocked entry is beyond the max-item cap but still rejects
            # the full submitted batch before any plan is persisted.
            manager.create(["price-key", "cot-key"], {})
        except PlanError as exc:
            assert exc.status == 409
            assert dependencies.COT_LABEL in exc.message
        else:
            raise AssertionError("blocked selection was accepted")
        assert manager.data["active"] is None
        assert not plan_path.exists()

        item = {"key": "cot-key", "code": "strategy", "status": "running"}
        assert manager._start(item) is False
        assert item["status"] == "waiting"
        assert dependencies.COT_LABEL in item["note"]
        assert flow.started == []
    finally:
        manager.shutdown()


def test_sampling_eligibility_excludes_imported_and_blocked_rows():
    idea = {"key": "idea:I01", "title": "title", "name": "name", "type": "main", "symbol": "EURUSD",
            "instrument": "fx", "score": 50, "tags": [], "complete": True, "n_questions": 0, "elements": {},
            "dependency": {"blocked": False}, "blocked": False, "generation_eligible": True,
            "fingerprint": "abc"}
    fresh = Inbox._row(idea, {})
    imported = Inbox._row(idea, {"imported_at": "2026-11-01T00:00:00Z"})
    blocked = Inbox._row({**idea, "blocked": True, "generation_eligible": False}, {})
    assert fresh["sampling_eligible"] is True
    assert imported["sampling_eligible"] is False
    assert blocked["sampling_eligible"] is False
