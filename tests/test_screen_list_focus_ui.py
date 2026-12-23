"""以唯讀測試資料開啟篩選列表，所有送單、重試均由記憶體攔截。"""
import pytest

from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401
from test_screen_lifecycle_ui import ROUTE, lifecycle


def strategy(code, name, version):
    return {"code": code, "name": name, "freeze": {"status": "frozen", "label": f"已凍結 v{version}", "version": version},
            "symbol": "EURUSD", "timeframe": "M15", "record_state": "none", "gate_statuses": [], "gate_results": {}}


def screen_data(reads):
    failed = strategy("smc_three", "SMC 五步法", 3)
    active = strategy("active", "仍在運行的策略", 1)
    ready = strategy("ready", "歐元長時段趨勢與價格動能策略", 2)
    history = {**strategy("archive", "歷史合格策略", 1), "record_state": "current", "passed": True,
               "stop_reason": "全部通過", "gate_statuses": ["pass", "pass"], "screened_at": "2026-12-01T12:00:00Z"}
    reads["/api/screen"] = {"strategies": [failed, active, ready, history]}
    eligibility = [{"code": s["code"], "name": s["name"], "version": s["freeze"]["version"],
                    "record_state": s["record_state"], "eligible": True, "reasons": []} for s in (failed, active, ready, history)]
    eligibility[0].update(state="error", recovery={"kind": "retry", "job_id": "failure", "worker": "auto"})
    eligibility[1].update(state="running", eligible=False)
    eligibility[3].update(state="done", eligible=False)
    queue = reads["/api/screen/jobs"] = {
        "strategies": eligibility, "summary": {"running": 1, "queued": 0},
        "workers": [{"id": "auto", "label": "自動", "enabled": True},
                    {"id": "remote-example", "label": "研究工作站", "enabled": True, "state": "offline"}],
        "jobs": [{"id": "running", "code": active["code"], "name": active["name"], "version": 1, "state": "running",
                  "progress": "檢查凍結版本"},
                 {"id": "failure", "code": failed["code"], "name": failed["name"], "version": 3, "state": "error",
                  "worker": "remote-example", "failure_kind": "worker_timeout",
                  "message": "Traceback (most recent call last):\n" + "raw diagnostic line\n" * 12}],
    }
    reads[ROUTE] = lifecycle({})
    reads["/api/projection/screen"] = {"panels": {"screen": {"summary": {"current": 1}}}}
    reads["/api/screen/cache"] = {"symbols": [], "jobs": []}
    return queue


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_list_shows_current_work_and_keeps_batch_filters_and_sort(console, width):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    screen_data(reads)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(ORIGIN + "/#/screen?view=tasks")
    main = page.locator("main")
    tasks = main.locator("#screen-tasks")
    expect(tasks.locator("h3")).to_be_focused()
    expect(tasks.locator(".screen-queue-summary")).to_have_text("1 項待處理，1 項運行中")
    expect(tasks.locator(".screen-task-reason")).to_have_text("研究工作站連線逾時，未收到回測結果。")
    expect(tasks.get_by_role("button", name="重試篩選 v3")).to_be_enabled()
    expect(tasks.get_by_role("link", name="仍在運行的策略")).to_be_visible()
    expect(tasks.locator(".screen-worker-warning")).to_contain_text("研究工作站 派工未連上")
    assert "Traceback" not in main.inner_text()
    expect(tasks.locator(".screen-worker-slots")).to_be_hidden()
    expect(main.locator(".screen-lifecycle")).to_be_hidden()
    expect(main.locator(".screen-cache")).to_be_hidden()
    expect(main.locator(".projection-slot")).to_be_hidden()
    assert not writes

    main.get_by_role("button", name="選擇策略", exact=True).click()
    expect(main.get_by_role("heading", name="策略列表")).to_be_focused()
    table = main.locator(".screen-strategy-table")
    check = main.get_by_role("checkbox", name="勾選 ready", exact=True)
    expect(table.locator('[data-screen-code="smc_three"]')).to_be_disabled()
    expect(main.get_by_role("group", name="批次篩選")).to_have_count(0)
    name = table.get_by_role("link", name="打開策略 ready：歐元長時段趨勢與價格動能策略")
    expect(name).to_have_text("歐元長時段趨勢與價格動能策略")
    expect(name).to_have_attribute("href", "#/screen/ready")
    expect(table.locator("thead th:visible")).to_have_count(4)
    assert main.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    check.check()
    main.get_by_label("排序", exact=True).select_option("gates")
    expect(table.locator("tbody tr").first).to_contain_text("歷史合格策略")
    main.get_by_role("button", name="進階欄位", exact=True).click()
    expect(table.get_by_role("columnheader", name="最後篩選")).to_be_visible()
    expect(check).to_be_checked()
    main.get_by_role("button", name="收合進階欄位", exact=True).click()
    main.get_by_label("狀態", exact=True).select_option("passed")
    expect(table.locator("tbody tr")).to_have_count(1)
    expect(main.locator(".screen-selected")).to_contain_text("其中 1 項不在目前篩選中")
    replies["/api/screen/jobs"] = {"jobs": [{"code": "ready"}], "rejected": []}
    page.once("dialog", lambda dialog: dialog.accept())
    main.get_by_role("button", name="加入篩選隊列", exact=True).click()
    expect(main.locator(".screen-batch")).to_contain_text("已加入 1 項")
    assert writes == [("/api/screen/jobs", {"items": [{"code": "ready", "version": 2}], "worker": "auto"})]


@pytest.mark.parametrize("width", [320, 1280])
def test_history_sync_follows_subscriptions_without_changing_manual_choices(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    queue = screen_data(reads)
    workers = ["windows-office", "windows-mt4"]
    queue["workers"] = [{"id": worker, "enabled": True, "label": worker} for worker in workers]
    cache = reads["/api/screen/cache"]
    cache.update(auto_sync_workers=workers, auto_symbols=["EURUSD", "AUDUSD"], symbols=[
        {"symbol": "EURUSD", "files": 1, "bytes": 23, "revision": "r1"},
        {"symbol": "AUDUSD", "files": 0, "bytes": 0},
    ], jobs=[{"id": "auto-eur", "worker": "windows-mt4", "symbols": ["EURUSD"], "trigger": "auto",
              "state": "done", "verified_revisions": {"EURUSD": "r1"}}])
    page.set_viewport_size({"width": width, "height": 880})
    page.goto(ORIGIN + "/#/screen")
    summary = page.locator(".screen-list-tool > summary").filter(has_text="歷史資料同步")
    panel = page.locator("main .screen-cache")
    auto = panel.locator(".screen-cache-auto")
    expect(auto).to_be_hidden()
    summary.click()
    expect(auto).to_contain_text("自動同步已開啟 · 辦公室工作站、家用工作站")
    expect(auto).to_contain_text("EURUSD、AUDUSD")
    expect(auto).to_contain_text("AUDUSD 等待主控")
    expect(panel.locator("input[value=EURUSD]")).to_be_hidden()
    panel.locator(".screen-cache-manual > summary").click()
    panel.locator("input[value=EURUSD]").check()
    cache["symbols"][1].update(files=1, bytes=12, revision="r2")
    cache["jobs"].insert(0, {"id": "auto-aud", "worker": "windows-mt4", "symbols": ["AUDUSD"], "trigger": "auto",
                            "state": "error", "retry_after": 1, "message": "SCP rc=1, type=connection_timeout"})
    page.clock.fast_forward(10100)
    expect(auto).not_to_contain_text("等待主控")
    expect(panel.locator('[data-worker="windows-mt4"] .screen-cache-card-head')).to_contain_text("等待自動重試")
    expect(panel.locator('[data-worker="windows-office"] .screen-cache-card-head')).to_contain_text("等待自動同步")
    assert "SCP rc" not in panel.inner_text()
    expect(panel.locator("input[value=EURUSD]")).to_be_checked()
    expect(panel.locator("input[value=AUDUSD]")).not_to_be_checked()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    cache["auto_error"] = "無法讀取歷史品種訂閱"
    page.clock.fast_forward(10100)
    expect(auto.get_by_role("alert")).to_contain_text("自動同步待確認")
    expect(auto).not_to_contain_text("自動同步已開啟")
    summary.click()
    expect(summary.locator(".screen-tool-warning")).to_be_visible()
    assert not writes


def test_paused_grid_only_matches_the_current_batch_and_frozen_version(console):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    queue = screen_data(reads)
    row = strategy("alpha", "暫停候選", 3)
    row.update(tune_required="正式調優", formal_tuning={
        "state": "grid", "grid_id": "cccccccccccc", "label": "首輪網格調優",
    })
    reads["/api/screen"]["strategies"].append(row)
    batch = {"id": "cccccccccccc", "code": "alpha", "version": 3, "state": "paused", "message": "工作站記憶體不足"}
    queue["workers"][1]["tuning"] = {"active": 0, "queued": 0, "slots": 1, "batches": [batch]}
    page.goto(ORIGIN + "/#/screen")
    label = page.locator("a[data-tuning-code=alpha]")
    expect(label).to_have_text("正式調優暫停")
    batch.update(version=2)
    page.clock.fast_forward(2600)
    expect(label).to_have_text("首輪網格調優")
    assert not writes


def test_unknown_attempt_and_missing_queue_do_not_claim_a_current_result(console):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    queue = screen_data(reads)
    queue["strategies"][0]["recovery"]["job_id"] = "outside-recent-history"
    page.goto(ORIGIN + "/#/screen")
    tasks = page.locator("#screen-tasks")
    expect(tasks.locator(".screen-task-reason")).to_contain_text("原因待確認")
    assert "連線逾時" not in tasks.inner_text()
    ready = page.locator("tr").filter(has=page.locator('[data-screen-code="ready"]'))
    expect(ready).to_contain_text("可加入篩選")
    reads["/api/screen/jobs"] = (404, {"error": "篩選任務來源未啟用"})
    page.clock.fast_forward(2600)
    expect(tasks.get_by_text("篩選任務讀取失敗", exact=False)).to_be_visible()
    expect(tasks.get_by_role("button", name="重試篩選 v3")).to_be_disabled()
    expect(ready).to_contain_text("送篩資格待確認")
    expect(ready.get_by_role("checkbox")).to_be_disabled()
    reads["/api/screen/jobs"] = queue
    page.clock.fast_forward(2600)
    expect(ready).to_contain_text("可加入篩選")
    expect(ready.get_by_role("checkbox")).to_be_enabled()
    reads["/api/screen/jobs"] = (404, {"error": "篩選任務來源未啟用"})
    page.reload()
    expect(tasks.get_by_text("篩選任務待確認", exact=False)).to_be_visible()
    expect(page.locator(".screen-strategy-table")).to_be_visible()
    assert not writes


def test_failed_formal_tuning_has_a_short_reason_and_opens_the_existing_batch(console):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    screen_data(reads)
    row = strategy("pd_array", "PD Array", 2)
    row.update(tune_required="正式調優", formal_tuning={
        "state": "error", "label": "調優執行異常", "failed": 1,
        "grid_progress": {"status": "failed"},
        "message": "CaseFailure: SCP rc=1 connection_timeout\n/Users/example/.cache/research/results",
    })
    reads["/api/screen"]["strategies"].append(row)
    page.goto(ORIGIN + "/#/screen")
    result = page.locator(".screen-strategy-table tr").filter(has=page.locator("[data-screen-code=pd_array]"))
    link = result.locator("a[data-tuning-code]")
    expect(link).to_have_attribute("href", "#/screen/pd_array?view=tuning")
    expect(link).to_have_text("正式調優中斷")
    expect(result).to_contain_text("連線逾時")
    expect(result.locator(".dot.warn")).to_be_visible()
    for term in ("CaseFailure", "SCP", ".cache", "connection_timeout"):
        assert term not in page.locator("main").inner_text()
    assert not writes
