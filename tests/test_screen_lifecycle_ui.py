"""在控制台的篩選頁操作生命週期圖，所有 HTTP 回覆均由記憶體提供。"""
from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401 — 共用離線 Chromium fixtures


ROUTE = "/api/screen/_lifecycle"
STAGES = (("first", "首輪篩選"), ("correlation", "相關性去重"), ("second", "第二輪保留段驗證"),
          ("shadow", "影子"), ("mount", "掛載資格"), ("package", "策略包核准與簽名"), ("execution", "工作站執行"))
SHADOW_RULE = "即時觀察滿 3 個日曆月、至少平倉 20 筆、對帳全過，期望值不低於首輪下界。"


def lifecycle(rows, omitted=0, warnings=()):
    return {"stages": [{"key": key, "label": label, "count": len(rows.get(key, [])), "rows": rows.get(key, [])}
                       for key, label in STAGES],
            "total": sum(map(len, rows.values())), "omitted": omitted, "warnings": list(warnings),
            "shadow_rule": SHADOW_RULE}


def screen_reads(reads):
    reads["/api/screen"] = {"strategies": [{"code": "breakout_eu", "name": "歐盤突破", "symbol": "EURUSD",
                                           "timeframe": "H1", "freeze": {"status": "frozen", "label": "已凍結", "version": 2},
                                           "version": 2, "record_state": "none", "gate_results": {}, "gate_statuses": []}]}
    reads["/api/screen/jobs"] = {"strategies": [{"code": "breakout_eu", "version": 2, "eligible": True, "reasons": []}],
                                 "jobs": [], "summary": {}, "workers": []}
    reads["/api/screen/cache"] = {"symbols": [], "jobs": []}


def test_lifecycle_chart_filters_and_keyboard_on_wide_and_narrow_screens(console, tmp_path):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    screen_reads(reads)
    row = {"code": "breakout_eu", "name": "歐盤突破", "symbol": "EURUSD", "version": 2, "detail": "尚未開始即時觀察。"}
    other = {"code": "gold_pullback", "name": "黃金回調", "symbol": "XAUUSD", "version": 3, "detail": "即時觀察已滿 2 個月，累計平倉 16 筆。"}
    data = lifecycle({"first": [{**row, "code": "tokyo_open", "name": "東京開盤", "detail": "等待首輪篩選。"}],
                      "correlation": [{**row, "code": "session_range", "name": "時段區間", "detail": "等待相關性去重。"}],
                      "second": [{**row, "code": "london_range", "name": "倫敦盤整", "detail": "保留段正在驗證。"}],
                      "shadow": [row, other],
                      "package": [{**row, "code": "trend_eu", "name": "歐盤趨勢", "detail": "等待策略包核准。"}],
                      "execution": [{**row, "code": "gold_paper", "name": "黃金紙上策略", "detail": "紙上版本已生效。"}]},
                     omitted=3)
    reads[ROUTE] = data
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    page.emulate_media(color_scheme="dark")
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(ORIGIN + "/#/screen")
    chart = page.get_by_role("region", name="策略生命週期", exact=True)
    expect(chart).to_be_hidden()
    page.locator(".screen-list-tool > summary", has_text="策略生命週期").click()
    buttons = chart.locator(".screen-lifecycle-stage")
    expect(buttons).to_have_count(7)
    names = [b.get_attribute("aria-label") for b in buttons.all()]
    assert names == [f"{s['label']}，{s['count']} 個策略" for s in data["stages"]]
    points = "els => els.map(el => [el.getBoundingClientRect().left, el.getBoundingClientRect().top])"
    wide = buttons.evaluate_all(points)
    assert all(abs(y - wide[0][1]) <= 1 for _, y in wide) and wide[0][0] < wide[-1][0]

    checkbox = page.get_by_role("checkbox", name="勾選 breakout_eu", exact=True)
    checkbox.check()
    for stage in data["stages"]:
        button = chart.get_by_role("button", name=f"{stage['label']}，{stage['count']} 個策略", exact=True)
        button.focus()
        button.press("Space")
        expect(button).to_have_attribute("aria-pressed", "true")
        expect(chart.locator("table tbody tr")).to_have_count(stage["count"])
        if not stage["rows"]:
            expect(chart.get_by_text("目前沒有策略停在這一關。")).to_be_visible()
        for item in stage["rows"]:
            link = chart.get_by_role("link", name=item["name"])
            expect(link).to_have_attribute("href", "#/strategies/" + item["code"])
            expect(link).to_contain_text("v" + str(item["version"]))
            expect(chart.get_by_text(item["detail"], exact=True)).to_be_visible()
    expect(chart.get_by_text("工作站已回報此版本生效，包含紙上執行。成交紀錄與真倉開關需另外核實。")).to_be_visible()
    shadow = chart.get_by_role("button", name="影子，2 個策略")
    shadow.click()
    expect(chart.get_by_text(SHADOW_RULE)).to_be_visible()
    expect(checkbox).to_be_checked()
    assert sum(url.endswith(ROUTE) for url in requests) == 1
    chart.screenshot(path=str(tmp_path / "screen-lifecycle.png"))

    page.set_viewport_size({"width": 390, "height": 844})
    narrow = buttons.evaluate_all(points)
    assert all(abs(x - narrow[0][0]) <= 1 for x, _ in narrow) and narrow[0][1] < narrow[-1][1]
    assert chart.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    close = chart.get_by_role("button", name="收起名單")
    close.click()
    expect(shadow).to_be_focused()
    expect(chart.locator("table")).to_have_count(0)
    assert not writes


def test_read_failure_retry_retains_selected_stage_and_updates_empty_counts(console):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    screen_reads(reads)
    reads[ROUTE] = (503, {"error": "離線"})
    page.goto(ORIGIN + "/#/screen")
    chart = page.get_by_role("region", name="策略生命週期", exact=True)
    expect(chart).to_be_hidden()
    page.locator(".screen-list-tool > summary", has_text="策略生命週期").click()
    retry = chart.get_by_role("button", name="重試讀取流程圖")
    expect(retry).to_be_visible()
    expect(chart.locator(".screen-lifecycle-stage")).to_have_count(0)
    rows = [{"code": f"alpha_{i}", "name": f"候選 {i}", "symbol": "EURUSD", "version": 1, "detail": "等待首輪。"}
            for i in range(12)]
    reads[ROUTE] = lifecycle({"first": rows}, warnings=["工作站最新回報尚待更新。"])
    retry.click()
    chart.get_by_role("button", name="首輪篩選，12 個策略").click()
    expect(chart.get_by_text("工作站最新回報尚待更新。")).to_be_visible()
    expect(chart.locator("tbody tr")).to_have_count(10)
    chart.get_by_role("button", name="下一頁").click()
    expect(chart.locator("tbody tr")).to_have_count(2)
    reads[ROUTE] = (503, {"error": "離線"})
    chart.get_by_role("button", name="更新流程圖").click()
    expect(chart.get_by_text("更新失敗，仍顯示上次讀到的策略名單。")).to_be_visible()
    expect(chart.get_by_text("工作站最新回報尚待更新。")).to_be_visible()
    expect(chart.locator("tbody tr")).to_have_count(2)
    reads[ROUTE] = lifecycle({}, omitted=12)
    retry.click()
    expect(chart.get_by_role("button", name="首輪篩選，0 個策略")).to_have_attribute("aria-pressed", "true")
    expect(chart.get_by_text("目前沒有策略停在這一關。")).to_be_visible()
    expect(chart.get_by_text("未納入 12 個", exact=False)).to_be_visible()
    assert not writes
