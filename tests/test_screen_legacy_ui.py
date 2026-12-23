"""篩選列表與舊版詳情的唯讀導覽及處置。所有 API 請求都在測試頁面攔截。"""
import pytest

from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401
from test_screen_list_focus_ui import screen_data, strategy


BASE = "/api/screen/cz1"
PATH = BASE + "/legacy-review"


def setup_legacy(reads):
    queue = screen_data(reads)
    row = strategy("cz1", "舊版策略與多週期趨勢確認" * 4, 1)
    row.update(archived={"passed": False, "stopped_at": 2}, legacy_disposition="review")
    job = {"version": 1, "code": "cz1", "eligible": False, "state": "idle", "record_state": "none",
           "legacy_screen": True, "legacy_disposition": "review", "reasons": ["版本不含兩輪制來源"]}
    reads["/api/screen"]["strategies"].append(row)
    queue["strategies"].append(job)
    reads[BASE], reads[BASE + "/job"] = row, job
    reads[PATH] = {"code": "cz1", "version": 1, "status": "pending", "category": "manual",
                   "actions": ["review"], "revision": "a"*64, "trade_count": 56, "sheet_sha256": "c"*64,
                   "evidence": {"verify_start": "2017-01-01T00:00:00Z", "verify_end": "2020-01-01T00:00:00Z"},
                   "history": [{"status": "review", "note": "上次的處理說明"}]}


@pytest.mark.parametrize("width", [320, 390, 1920])
def test_list_and_detail_share_layout_and_only_show_current_action(console, width):
    from playwright.sync_api import expect
    page, reads, _, writes = console
    setup_legacy(reads)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(ORIGIN + "/#/screen")
    page.get_by_label("狀態", exact=True).select_option("legacy")
    page.get_by_label("搜尋代號或名稱").fill("cz1")
    table = page.locator(".screen-strategy-table")
    entry = table.locator("[data-legacy-code=cz1]")
    expect(entry).to_be_visible()
    expect(table).to_contain_text("舊版資格待核對")
    expect(table.get_by_role("checkbox")).to_have_count(0)
    if width < 760:
        filters = page.locator(".screen-filters")
        assert filters.evaluate("el => [...el.querySelectorAll('input,select')].every(x => x.offsetHeight >= 44)")
    assert "上次處置" not in table.inner_text()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    box = page.locator(".screen-list-tasks").bounding_box()
    entry.click()
    action = page.get_by_role("button", name="轉人工複核")
    expect(action).to_be_enabled()
    expect(page.locator(".screen-conclusion:visible")).to_have_text("需要核對策略來源")
    detail = page.locator(".screen-outcome:visible").bounding_box()
    assert (box["x"], box["width"]) == (detail["x"], detail["width"])
    visible = page.locator("main").inner_text()
    for hidden in ("上次的處理說明", "56 筆", "2017-01-01", "門 2", "重新讀取證據", "校驗成交", "SHA-256"):
        assert hidden not in visible
    expect(page.locator("main textarea")).to_be_hidden()
    page.locator(".screen-legacy-evidence > summary").click()
    expect(page.get_by_text("56 筆", exact=True)).to_be_visible()
    expect(page.get_by_text("2017-01-01 至 2020-01-01", exact=False)).to_be_visible()
    page.get_by_text("核對凍結與來源指紋").click()
    expect(page.get_by_text("c" * 64)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_role("link", name="返回列表").click()
    expect(page.get_by_label("狀態", exact=True)).to_have_value("legacy")
    expect(page.get_by_label("搜尋代號或名稱")).to_have_value("cz1")
    link = table.locator('a[data-focus-key="screen-name-cz1"]')
    expect(link).to_be_focused()
    link.click()
    expect(action).to_be_visible()
    assert writes == []


def test_legacy_review_followup_requires_note_and_does_not_start_screening(console):
    from playwright.sync_api import expect
    page, reads, replies, writes = console
    setup_legacy(reads)
    page.goto(ORIGIN + "/#/screen/cz1?view=legacy")
    replies[PATH] = {**reads[PATH], "status": "review", "revision": "b"*64, "actions": ["close_review", "defer"]}
    page.get_by_role("button", name="轉人工複核").click()
    close = page.get_by_role("button", name="記錄結論並結案")
    expect(close).to_be_disabled()
    expect(page.locator(".screen-conclusion:visible")).to_have_text("待人工複核")
    page.locator("main textarea").fill("來源已核對")
    replies[PATH] = {**reads[PATH], "status": "closed", "revision": "d"*64, "actions": ["reopen"]}
    close.click()
    expect(page.locator(".screen-conclusion:visible")).to_have_text("人工複核已結案")
    expect(page.locator("main textarea")).to_be_hidden()
    page.locator(".screen-legacy-optional summary").click()
    expect(page.get_by_role("button", name="重開人工複核")).to_be_disabled()
    assert writes == [(PATH, {"action": "review", "revision": "a"*64, "note": ""}),
                      (PATH, {"action": "close_review", "revision": "b"*64, "note": "來源已核對"})]


def test_qualification_returns_to_current_action_without_submitting_a_screen(console):
    from playwright.sync_api import expect
    page, reads, replies, writes = console
    setup_legacy(reads)
    reads[PATH].update(category="qualifiable", actions=["qualify", "review"])
    page.goto(ORIGIN + "/#/screen/cz1?view=legacy")
    qualify = page.get_by_role("button", name="依證據補辦資格")
    expect(qualify).to_be_enabled()
    expect(page.get_by_role("button", name="開始篩選")).to_have_count(0)
    replies[PATH] = {**reads[PATH], "status": "qualified", "revision": "b"*64, "actions": []}
    reads[BASE + "/job"].update(legacy_screen=False, legacy_disposition="qualified", eligible=True, reasons=[])
    qualify.click()
    expect(page.locator(".screen-conclusion:visible")).to_have_text("可以開始篩選")
    expect(page.get_by_role("button", name="開始篩選")).to_be_enabled()
    page.locator(".screen-legacy-record > summary").click()
    expect(page.locator(".screen-legacy .screen-conclusion")).to_have_text("已補辦資格")
    assert writes == [(PATH, {"action": "qualify", "revision": "a"*64, "note": ""})]


def test_current_result_keeps_historical_evidence_on_demand(console):
    from playwright.sync_api import expect
    page, reads, _, writes = console
    setup_legacy(reads)
    reads[BASE].update(record_state="current", record={"version": 1, "ruleset_id": "two_round_v2", "passed": True})
    reads[BASE + "/job"].update(record_state="current", legacy_screen=False, legacy_disposition="qualified")
    reads[PATH].update(status="qualified", category="qualifiable", actions=[])
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    page.goto(ORIGIN + "/#/screen/cz1")
    expect(page.locator(".screen-conclusion:visible")).to_have_text("首輪檢查通過")
    assert "本版新制未開始" not in page.locator("main").inner_text()
    assert not any(url.endswith(PATH) for url in requests)
    page.locator(".screen-legacy-record > summary").click()
    expect(page.locator(".screen-legacy .screen-conclusion")).to_have_text("已補辦資格")
    assert sum(url.endswith(PATH) for url in requests) == 1
    assert not writes


@pytest.mark.parametrize("problem", ["version", "failed", "stale", "unknown"])
def test_unconfirmed_legacy_never_offers_a_write(console, problem):
    from playwright.sync_api import expect
    page, reads, _, writes = console
    setup_legacy(reads)
    if problem == "stale":
        reads[BASE + "/job"]["version"] = 2
    elif problem == "version":
        reads[PATH]["version"] = 2
    elif problem == "unknown":
        reads[PATH]["category"] = "unknown"
    else:
        reads[PATH] = (503, {"error": "讀取失敗"})
    page.goto(ORIGIN + "/#/screen/cz1?view=legacy")
    expect(page.locator(".screen-conclusion:visible")).to_contain_text("待確認")
    expect(page.locator("button[data-legacy-action]")).to_have_count(0)
    assert writes == []
