"""History workstation controls. Network requests are intercepted, including manual sync."""
import pytest

from test_data_health_ui import DATA, SYMBOLS, setup_page, visit
from test_genflow_service_ui import chromium, console  # noqa: F401

CACHE = "/api/screen/cache"
OFFICE, HOME = "windows-office", "windows-mt4"


def arrange(console, width=1280):
    page, reads, replies, writes = setup_page(console, width)
    data = reads[DATA]
    data["connections"] = {"devices": [
        {"id": OFFICE, "station": "normal", "feed": "link_down"},
        {"id": HOME, "station": "normal", "feed": "normal"},
    ]}
    data["tracking"] = {"oanda": "unauthorized", "symbols": {
        s: {"enabled": s in SYMBOLS, "can_update": True, "state": "watching"} for s in (*SYMBOLS, "AUDUSD")}}
    data["symbols"]["AUDUSD"] = {"history_only": True, "pip_size": .01}
    data["coverage"]["AUDUSD"] = {"state": "archived"}
    manifest = [{"symbol": s, "files": 9, "revision": s + "-r1", "selection_version": "a"}
                for s in (*SYMBOLS, "AUDUSD")]
    verified = {"symbols": list(SYMBOLS), "state": "done", "updated": "2026-12-20T12:34:00Z",
                "verified_revisions": {s: s + "-r1" for s in SYMBOLS},
                "selection_versions": {s: "a" for s in SYMBOLS}}
    reads[CACHE] = {"research_version": "owner.1", "sync_workers": [OFFICE, HOME],
                    "auto_sync_workers": [OFFICE, HOME], "auto_symbols": list(SYMBOLS),
                    "symbols": manifest, "jobs": [
                        {"id": "error", "worker": HOME, "symbols": ["XAUUSD"], "state": "error",
                         "trigger": "auto", "retry_after": 1, "message": "SCP internal error"},
                        {"id": "old", "worker": OFFICE, "symbols": ["AUDUSD"], "state": "error"},
                        {"id": "home", "worker": HOME, **verified},
                        {"id": "office", "worker": OFFICE, **verified}]}
    return page, reads, replies, writes


def station(page, worker):
    return page.locator(f'.history-device[data-worker="{worker}"]')


@pytest.mark.parametrize("width", [320, 390, 768, 1280])
def test_station_overview_independent_evidence_and_keyed_details(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = arrange(console, width)
    cache = reads[CACHE]
    extra = "station-long-name-extra-workstation"
    cache["sync_workers"].append(extra)
    reads[DATA]["connections"]["devices"].append({"id": "feed-only", "station": "normal", "feed": "normal"})
    cache["jobs"].append({"id": "retired", "worker": "fxcm-usdreal03", "state": "error", "symbols": ["EURUSD"]})
    view = visit(page)
    office, home = station(page, OFFICE), station(page, HOME)
    expect(office).to_contain_text("回傳中斷")
    expect(office.locator("summary")).to_contain_text("已對齊")
    expect(home.locator("summary")).to_contain_text("等待自動重試")
    expect(station(page, extra)).to_contain_text("待確認")
    expect(station(page, "feed-only")).to_contain_text("未啟用研究同步")
    expect(station(page, "feed-only").get_by_role("button")).to_have_count(0)
    expect(view.locator(".history-device").last).to_contain_text("授權失敗")
    expect(view.locator(".history-device").last.get_by_role("button")).to_have_count(0)
    expect(view.locator(".history-device")).to_have_count(5)
    assert not any(s in view.locator(".history-links").inner_text()
                   for s in ("EURUSD", "AUDUSD", "12:34", "SCP", "fxcm", "來源檔"))
    assert view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    summary = home.locator("summary")
    summary.focus()
    summary.press("Enter")
    expect(home).to_contain_text("2026-12-20 12:34")
    expect(home.locator(".history-alignment-symbol")).to_have_count(2)
    assert "AUDUSD" not in home.inner_text() and "SCP" not in home.inner_text()
    cache["jobs"].pop(0)
    page.clock.fast_forward(15100)
    expect(summary).to_contain_text("已對齊")
    expect(summary).to_be_focused()
    expect(home.locator(".history-alignment-info")).to_be_visible()
    assert view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    assert home.evaluate("""row => {
      const a = row.querySelector("summary").getBoundingClientRect();
      const b = row.querySelector("button").getBoundingClientRect();
      return a.right <= b.left || a.bottom <= b.top;
    }""")
    assert writes == []


def test_manual_alignment_rechecks_manifest_targets_one_worker_and_blocks_duplicates(console):
    from playwright.sync_api import expect

    page, reads, _, writes = arrange(console)
    cache = reads[CACHE]
    headers = []
    job = {"id": "manual", "worker": OFFICE, "symbols": list(SYMBOLS), "state": "queued"}

    def accept(route):
        if route.request.method != "POST":
            return route.fallback()
        headers.append(route.request.headers.get("x-research-version"))
        writes.append((route.request.url.split("generation.test")[1], route.request.post_data_json))
        cache["jobs"].insert(0, job)
        route.fulfill(status=202, json={"jobs": [job]})

    page.route("**/api/screen/cache", accept)
    visit(page)
    office, home = station(page, OFFICE), station(page, HOME)
    button = office.get_by_role("button", name="辦公室工作站 立即對齊")
    expect(button).to_be_enabled()
    button.evaluate("(button) => { button.click(); button.click(); }")
    expect(office.locator("summary")).to_contain_text("排隊中")
    expect(office.locator("button")).to_be_disabled()
    expect(home.locator("button")).to_be_enabled()
    assert headers == ["owner.1"]
    job.update(state="syncing")
    page.clock.fast_forward(5100)
    expect(office.locator("summary")).to_contain_text("對齊中")
    job.update(state="done", verified_revisions={s: s + "-r1" for s in SYMBOLS},
               selection_versions={s: "a" for s in SYMBOLS}, updated="2026-12-20T12:35:00Z")
    page.clock.fast_forward(5100)
    expect(office.locator("summary")).to_contain_text("已對齊")
    expect(button).to_be_enabled()
    assert writes == [(CACHE, {"workers": [OFFICE], "symbols": list(SYMBOLS)})]


def test_expired_changed_and_unverifiable_receipts_never_count_as_aligned(console):
    from playwright.sync_api import expect

    page, reads, _, writes = arrange(console)
    cache = reads[CACHE]
    job = cache["jobs"][-1]
    job["recheck_due"] = True
    visit(page)
    office = station(page, OFFICE)
    expect(office.locator("summary")).to_contain_text("待重新核對")
    office.locator("summary").click()
    del job["recheck_due"]
    cache["symbols"][0]["selection_version"] = "new"
    cache["symbols"][1]["revision"] = "new"
    page.clock.fast_forward(15100)
    expect(office).to_contain_text("本機資料已變更")
    assert "已對齊" not in office.inner_text()
    job.pop("verified_revisions")
    cache["symbols"][0].update(files=0)
    page.clock.fast_forward(15100)
    expect(office.locator("summary")).to_contain_text("等待主控行情")
    expect(office).to_contain_text("本機無來源檔")
    assert "已對齊" not in office.inner_text()
    cache["symbols"][1].update(files=0)
    page.clock.fast_forward(15100)
    expect(office.locator("button")).to_be_disabled()
    assert writes == []


def test_sync_failure_does_not_break_health_and_click_rechecks_subscriptions(console):
    from playwright.sync_api import expect

    page, reads, _, writes = arrange(console)
    cache = reads[CACHE]
    view = visit(page)
    office = station(page, OFFICE)
    expect(office.locator("summary")).to_contain_text("已對齊")
    reads[CACHE] = (503, {"error": "internal"})
    page.clock.fast_forward(15100)
    expect(office).to_contain_text("對齊狀態待確認")
    expect(office.locator("button")).to_be_disabled()
    expect(view.get_by_role("button", name="更新行情與 COT")).to_be_enabled()
    expect(view.locator("article").first).to_contain_text("未發現缺漏")
    assert "internal" not in view.inner_text() and "已對齊" not in office.inner_text()
    reads[CACHE] = cache
    view.get_by_role("button", name="重新檢查", exact=True).click()
    expect(office.locator("button")).to_be_enabled()
    cache["auto_symbols"].remove("EURUSD")
    office.locator("button").click()
    expect(office).to_contain_text("品種清單待確認")
    expect(office.locator("button")).to_be_disabled()
    assert writes == []


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_dispatch_failure_with_current_heartbeat_never_enables_sync(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = arrange(console, width)
    office, home = reads[DATA]["connections"]["devices"]
    office.update(station="error", interfaces=[{"reason": "expired"}])
    home.update(station="error", interfaces=[{"reason": "online"}])
    view = visit(page)
    row = station(page, HOME)
    dispatch = row.locator(":scope > .history-connection").first
    expect(dispatch.locator("b.warn")).to_have_text(["在線", "派工重連中"])
    assert dispatch.evaluate("""cell => {
        const [dot, online, retry] = Array.from(cell.children, el => el.getBoundingClientRect());
        return dot.top < online.bottom && dot.bottom > online.top && retry.height <= online.height + 1;
    }""")
    expect(row.get_by_text("正常", exact=True)).to_be_visible()
    expect(row.locator("button")).to_be_disabled()
    expect(station(page, OFFICE)).to_contain_text("連線異常")
    expect(station(page, OFFICE)).to_contain_text("回傳中斷")
    assert view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")

    home.update(feed="error", interfaces=[{"reason": "expired"}], pull_connected=True)
    page.clock.fast_forward(61000)
    expect(dispatch.locator("b.warn")).to_have_text(["在線", "派工重連中"])
    expect(row).to_contain_text("連線異常")
    expect(row.locator("button")).to_be_disabled()
    home.pop("pull_connected")
    home.update(feed="reconnecting", interfaces=[])
    page.clock.fast_forward(61000)
    expect(row).to_contain_text("連線不穩")
    expect(row).to_contain_text("正在重連")
    expect(row).not_to_contain_text("在線")
    expect(row.locator("button")).to_be_disabled()
    home.update(feed="error", interfaces=[{"reason": "broker_down"}])
    page.clock.fast_forward(61000)
    expect(row).to_contain_text("連線異常")
    expect(dispatch.locator("b.warn")).to_have_text(["在線", "派工重連中"])
    expect(row.locator("button")).to_be_disabled()
    home.update(station="normal")
    page.clock.fast_forward(61000)
    expect(row).not_to_contain_text("派工重連中")
    expect(row).to_contain_text("連線異常")
    expect(row.locator("button")).to_be_enabled()
    home.update(feed="receiver_stopped", interfaces=[])
    page.clock.fast_forward(61000)
    expect(dispatch).to_have_text("正常")
    expect(row).to_contain_text("接收器未回報")
    expect(row).not_to_contain_text("未啟動")
    home.update(station="error")
    page.clock.fast_forward(61000)
    expect(dispatch.locator("b.warn")).to_have_text(["在線", "派工重連中"])
    expect(row).to_contain_text("接收器未回報")
    expect(row.locator("button")).to_be_disabled()
    assert writes == []


def test_offline_station_and_rejected_post_no_automatic_resubmission(console):
    from playwright.sync_api import expect

    page, reads, replies, writes = arrange(console)
    reads[DATA]["connections"]["devices"][0]["station"] = "error"
    replies[CACHE] = (409, {"error": "raw protocol error"})
    visit(page)
    home = station(page, HOME)
    expect(station(page, OFFICE).locator("button")).to_be_disabled()
    home.locator("button").click()
    expect(home.get_by_role("alert")).to_contain_text("狀態已變更")
    page.clock.fast_forward(15500)
    assert "raw protocol" not in home.inner_text()
    assert writes == [(CACHE, {"workers": [HOME], "symbols": list(SYMBOLS)})]


def test_history_toggle_updates_both_stations_without_sending_sync_or_retaining_old_proof(console):
    from playwright.sync_api import expect

    page, reads, _, writes = arrange(console, 390)
    cache = reads[CACHE]
    cache["jobs"].insert(0, {"id": "old-aud", "worker": OFFICE, "state": "done", "symbols": ["AUDUSD"],
                             "selection_versions": {"AUDUSD": "a"}, "verified_revisions": {"AUDUSD": "AUDUSD-r1"}})
    office, home = station(page, OFFICE), station(page, HOME)

    def toggle(route):
        body = route.request.post_data_json
        writes.append((DATA + "/tracking", body))
        enabled = body["enabled"]
        reads[DATA]["tracking"]["symbols"]["AUDUSD"]["enabled"] = enabled
        cache["auto_symbols"] = [*SYMBOLS, "AUDUSD"] if enabled else list(SYMBOLS)
        cache["symbols"][-1]["selection_version"] = "b"
        route.fulfill(status=200, json=body)

    page.route("**/api/data/tracking", toggle)
    view = visit(page)
    expect(office.locator("summary")).to_contain_text("已對齊")
    expect(view.locator(".history-alignment-symbol")).to_have_count(4)
    view.get_by_role("button", name="AUDUSD 加入自動更新").click()
    expect(view.locator(".history-alignment-symbol")).to_have_count(6)
    expect(office.locator(".history-alignment-symbol").last).to_contain_text("待重新核對")
    expect(home.locator(".history-alignment-symbol").last).to_contain_text("等待自動同步")
    view.get_by_role("button", name="AUDUSD 移至離線").click()
    expect(view.locator(".history-alignment-symbol")).to_have_count(4)
    expect(view.locator(".history-links")).not_to_contain_text("AUDUSD")
    expect(office.locator("summary")).to_contain_text("已對齊")
    assert writes == [(DATA + "/tracking", {"symbol": "AUDUSD", "enabled": enabled}) for enabled in (True, False)]
