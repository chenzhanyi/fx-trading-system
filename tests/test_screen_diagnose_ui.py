"""操作篩選頁的唯讀名單，網路回覆全部在記憶體內。"""
from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401
from test_screen_diagnose import frozen, record, run, save
from test_screen_lifecycle_ui import screen_reads


def test_open_rejection_lists_and_switch_versions_without_writes(console, tmp_path):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    screen_reads(reads)
    directory, ident = frozen(tmp_path, "current_eu")
    record(directory, ident, net=-1)
    directory, ident = frozen(tmp_path, "previous_gold", version=2)
    record(directory, {**ident, "version": 1, "sheet_sha256": "c" * 64}, lower=-0.25)
    path = "/api/screen/_diagnose"
    reads[path] = (503, {})
    page.goto(ORIGIN + "/#/screen")
    panel = page.get_by_role("region", name="落選原因", exact=True)
    expect(panel).to_be_hidden()
    page.locator(".screen-list-tool > summary", has_text="落選原因").click()
    expect(panel.get_by_text("落選原因讀取失敗。", exact=True)).to_be_visible()
    reads[path] = run(tmp_path)
    panel.get_by_role("button", name="重試讀取落選原因").click()
    panel.locator("summary", has_text="期望值不為正（1）").click()
    expect(panel.get_by_role("link", name="current_eu", exact=False)).to_have_attribute("href", "#/screen/current_eu")
    expect(panel.get_by_role("heading", name="差一點合格")).to_be_visible()
    expect(panel.get_by_role("link", name="previous_gold", exact=False)).to_have_count(0)
    panel.get_by_role("combobox", name="落選記錄版本").select_option("stale")
    expect(panel.get_by_role("link", name="previous_gold v1", exact=True)).to_be_visible()
    expect(panel.get_by_role("cell", name="0.2500", exact=True)).to_be_visible()
    reads[path] = (503, {})
    panel.get_by_role("button", name="更新落選原因").click()
    expect(panel.get_by_text("更新失敗，目前顯示上次讀取的記錄。")).to_be_visible()
    assert not writes


def test_first_round_cost_split_and_interrupted_tuning_are_read_only(console, tmp_path):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    screen_reads(reads)
    for code in ["missing", "known"]:
        directory, ident = frozen(tmp_path, code)
        doc = record(directory, ident, net=-0.4)
        if code == "known":
            doc["round1"].update(gross_expectancy_pips=0.7, cost_per_trade_pips=1.1)
            save(directory / "篩選記錄.json", doc)
    data = run(tmp_path)
    data["backlog"] = [dict(code="yt_mlmsg7li9zy_2dd2_i01", version=3, category="tune_upload",
                            detail="上傳工作站時曾中斷，請查看原調優批次。")]
    reads["/api/screen/_diagnose"] = data
    page.goto(ORIGIN + "/#/screen")
    page.locator(".screen-list-tool > summary", has_text="落選原因").click()
    panel = page.get_by_role("region", name="落選原因", exact=True)
    expect(panel.get_by_text("1 份獲利被交易成本抵銷，1 份缺少可核對的成本")).to_be_visible()
    panel.locator("summary", has_text="期望值不為正（2）").click()
    panel.locator("summary", has_text="曾中斷調優（1）").click()
    for width in (390, 1360):
        page.set_viewport_size({"width": width, "height": 900})
        expect(panel.get_by_text("平均每筆原有獲利，扣除交易成本後已無盈利。")).to_be_visible()
        expect(panel.get_by_role("link", name="yt_mlmsg7li9zy_2dd2_i01 v3")).to_have_attribute(
            "href", "#/screen/yt_mlmsg7li9zy_2dd2_i01?view=tuning")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    panel.get_by_role("combobox", name="落選記錄版本").select_option("stale")
    expect(panel.locator("summary", has_text="曾中斷調優")).to_have_count(0)
    assert not writes
