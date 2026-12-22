"""策略庫首屏、從清單到策略詳情及重新生成的使用者流程。"""
import re

import pytest

from test_genflow_service_ui import ORIGIN, QUEUE, RUNNING, chromium, console  # noqa: F401


def item(code, group, title, label, href=None, action="查看詳情"):
    return {"code": code, "name": title, "symbol": "EURUSD", "timeframe": "M1",
            "has_sheet": True, "has_code": True, "freeze": {"status": "frozen", "version": 1},
            "lifecycle": "frozen", "screen": {"state": "none"},
            "focus": {"group": group, "label": label, "href": href or "#/strategies/" + code,
                      "reason": "本版仍需核對交易成本與可用資料區間", "action": action}}


def rows():
    return [item("archive", "other", "已淘汰策略", "需重調"),
            item("tuning", "tune", "回撤後反轉", "待調優", "#/screen/tuning?view=tuning", "前往調優"),
            item("watch", "observing", "區間突破", "影子觀察中", "#/shadow/watch_pipe", "查看影子"),
            item("live", "live", "可評估策略", "可評估實盤", "#/real", "評估實盤"),
            item("paper", "shadow", "趨勢反轉" * 20, "可進影子"),
            item("screen", "screen", "待篩選策略", "待篩選", "#/screen/screen", "前往篩選"),
            {**item("uncertain", "other", "證據不全", "舊版"), "focus": None}]


def detail(row):
    return {**row, "params": [], "samples": [], "freeze_history": [], "commands": [], "runs": [],
            "sheet": "## 規則單\n技術說明", "results": {"version": 1, "charts": [], "summary": {
                "source": "單次回測", "symbol": "EURUSD", "timeframe": "M1", "run_id": "unique",
                "metrics": [{"key": "net_pnl_usd", "label": "淨損益", "value": 234, "unit": "USD"}]}}}


def prepare_regeneration(reads, code, **changes):
    path = f"/api/gen/{code}/regenerate"
    reads[path] = {"code": code, "new_code": code + "_rg1", "revision": "file_a", "symbol": "EURUSD",
                   "symbols": ["EURUSD"], "source": "收件庫原始想法", "models": {"sheet": "當前模型 high"},
                   "expected": {"owner": "flow-a", "queue": QUEUE}, "generation_service": RUNNING, **changes}
    return path


def no_overflow(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator(".catalog-section .table-wrap").evaluate_all(
        "(els) => els.every(el => el.scrollWidth <= el.clientWidth + 1)")


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_focus_then_archive_regeneration_and_back(console, width):
    from playwright.sync_api import expect
    page, reads, replies, writes = console
    page.set_viewport_size({"width": width, "height": 850})
    records = rows()
    reads["/api/strategies"] = {"strategies": records, "lifecycle": []}
    reads["/api/strategies/archive"] = detail(records[0])
    path = prepare_regeneration(reads, "archive")
    replies[path] = {"queued": True, "code": "archive_rg1"}
    page.goto(ORIGIN + "/#/strategies")
    tr = page.locator("main tbody tr")
    expect(tr).to_have_count(5)
    assert tr.evaluate_all("(rows) => rows.map(r => r.dataset.listRow)") == ["live", "paper", "watch", "screen", "tuning"]
    expect(tr.first.locator("td")).to_have_count(4)
    expect(tr.last.locator(".catalog-action")).to_have_attribute("href", "#/screen/tuning?view=tuning")
    assert "已淘汰策略" not in page.locator("main").inner_text()
    assert "格式檢查" not in page.locator("main").inner_text()
    no_overflow(page)
    page.get_by_label("按目前結論篩選").select_option(label="可進影子")
    expect(tr).to_have_count(1)
    expect(tr).to_contain_text("趨勢反轉")
    page.get_by_role("searchbox").fill("archive")
    page.get_by_role("button", name=re.compile("其他策略中有")).click()
    expect(tr).to_have_count(1)
    no_overflow(page)
    tr.locator("a.strategy-table-link").press("Enter")
    expect(page.locator(".strategy-results")).to_contain_text("234")
    expect(page.locator(".strategy-results a")).to_have_attribute("href", "#/run/unique")
    assert "凍結歷史" not in page.locator("main").inner_text()
    assert "加入影子運行" not in page.locator("main").inner_text()
    page.get_by_text("進階診斷與生成紀錄", exact=True).click()
    expect(page.get_by_text("凍結歷史", exact=True)).to_be_visible()
    page.get_by_text("進階診斷與生成紀錄", exact=True).click()
    button = page.get_by_role("button", name="重新生成", exact=True)
    button.click()
    expect(page.locator(".strategy-regenerate")).to_contain_text("當前模型 high")
    no_overflow(page)
    page.get_by_role("button", name="取消", exact=True).click()
    assert not writes
    button.click()
    page.get_by_role("button", name="確認並加入生成隊列").click()
    expect(page.get_by_role("link", name="查看新任務")).to_have_attribute("href", "#/gen/archive_rg1")
    assert writes == [(path, {"revision": "file_a", "expected": reads[path]["expected"]})]
    page.get_by_role("link", name="返回策略庫").click()
    expect(tr).to_have_count(1)
    expect(page.get_by_role("searchbox")).to_have_value("archive")
    expect(page.get_by_role("button", name=re.compile("其他策略"))).to_have_attribute("aria-pressed", "true")


def test_no_eligible_strategy_and_ambiguous_replies_do_not_repeat_requests(console):
    from playwright.sync_api import expect
    page, reads, replies, writes = console
    records = [rows()[0], rows()[-1]]
    reads["/api/strategies"] = {"strategies": records, "lifecycle": []}
    reads["/api/strategies/uncertain"] = detail(records[1])
    path = prepare_regeneration(reads, "uncertain", needs_text=True, symbol=None)
    replies[path] = (503, {"error": "未能確認結果"})
    page.goto(ORIGIN + "/#/strategies")
    expect(page.get_by_text("目前沒有可推進的策略")).to_be_visible()
    expect(page.locator("main tbody tr")).to_have_count(0)
    page.get_by_role("button", name="查看其他策略", exact=True).click()
    expect(page.locator("main tbody tr")).to_have_count(2)
    page.get_by_text("證據不全", exact=True).click()
    page.get_by_role("button", name="重新生成").click()
    page.get_by_label("生成品種").select_option("EURUSD")
    page.get_by_label("策略思路").fill("均線交叉")
    submit = page.get_by_role("button", name="確認並加入生成隊列")
    submit.click()
    expect(submit).to_be_disabled()
    expect(page.get_by_role("link", name="查看新任務")).to_have_attribute("href", "#/gen/uncertain_rg1")
    assert writes == [(path, {"revision": "file_a", "symbol": "EURUSD", "text": "均線交叉",
                              "expected": reads[path]["expected"]})]


def test_parent_chart_cannot_be_confused_with_current_results_and_filters_warning(console):
    from playwright.sync_api import expect
    page, reads, replies, writes = console
    code = "screen"
    sample = rows()[5]
    sample["gen"] = {"regenerated_from": "original", "state": "frozen", "label": "已凍結"}
    sample["focus"].update(attention=True, label="篩選中斷", reason="工作站未回傳結果。")
    sample["freeze"]["version"] = 3
    reads["/api/strategies"] = {"strategies": [sample], "lifecycle": []}
    chart = {"label": "正式高原 · 9876543210ab", "formal": True, "status": "selected",
             "metric": {"key": "expectancy_pips", "label": "每筆期望", "unit": "pips"},
             "axes": [{"key": "fast", "values": [5, 9]}],
             "points": [{"coords": [5], "value": 1.5, "n_trades": 7, "selected": True, "run_id": "prior"},
                        {"coords": [9], "value": -2.6, "n_trades": 12}]}
    record = {**detail(sample), "version": 3, "results": {"version": 3, "summary": None, "charts": [],
              "previous_selection": {"version": 2, "charts": [chart]}}}
    reads["/api/strategies/" + code] = record
    page.goto(ORIGIN + "/#/strategies")
    expect(page.locator("main .catalog-status.warn")).to_have_text("篩選中斷")
    expect(page.locator("main .catalog-reason")).to_have_text("工作站未回傳結果。")
    page.locator("main a.strategy-table-link").click()
    expect(page.locator(".result-empty")).to_contain_text("待確認")
    expect(page.get_by_role("link", name="查看原策略")).to_have_attribute("href", "#/strategies/original")
    expect(page.locator(".result-plot")).to_have_count(0)
    page.get_by_text("查看選參來源版 v2 的高原圖", exact=True).click()
    expect(page.locator(".result-plot")).to_be_visible()
    expect(page.locator(".result-sample-link a")).to_have_attribute("href", "#/run/prior")
    assert "9876543210ab" not in page.locator("main").inner_text()
    assert "1.50" not in page.locator(".result-empty").inner_text()
    record["results"]["previous_selection"]["version"] = 3
    page.reload()
    expect(page.locator(".result-empty")).to_be_visible()
    expect(page.get_by_text(re.compile("查看選參來源版"))).to_have_count(0)
    assert writes == []


def test_eligible_shadow_form_is_actionable_and_diagnostic_actions_load_on_demand(console):
    from playwright.sync_api import expect
    page, reads, replies, writes = console
    sample = rows()[4]
    reads["/api/strategies/paper"] = detail(sample)
    reads["/api/live"] = {"sources": [{"id": "station", "symbols": [{"symbol": "EURUSD", "last_bar": 123}]}]}
    reads["/api/shadow"] = []
    reads["/api/live-mounts/strategy/paper"] = {"eligible": False}
    page.goto(ORIGIN + "/#/strategies/paper")
    expect(page.get_by_role("form", name="加入影子運行")).to_be_visible()
    expect(page.get_by_label("行情來源")).to_have_value("station")
    expect(page.locator(".strategy-live-mount")).to_have_count(0)
    page.get_by_text("進階診斷與生成紀錄", exact=True).click()
    page.get_by_text("核對實盤掛載條件", exact=True).click()
    expect(page.locator(".live-mount-panel")).to_be_visible()
    assert writes == []
