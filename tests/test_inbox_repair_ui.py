"""收件庫原稿整理的瀏覽器流程。全部請求均在測試頁面攔截。"""
import pytest

from test_genflow_service_ui import IDLE, ORIGIN, QUEUE, RUNNING, chromium, console  # noqa: F401


ENDPOINT = "/api/inbox/repairs"
EXPECTED = {"owner": "fixture-service", "plan": IDLE, "queue": QUEUE}


def repair(number, state="available", message=""):
    return {"id": f"{number:064x}", "state": state, "message": message}


def snapshot(revision, queued=0, running=0, last=None):
    return {"revision": revision, "queued": queued, "running": running, "last": last}


def idea(key, name, source, **fields):
    return {"key": key, "name": name, "title": name, "symbol": "EURUSD", "tags": [], "type": "main",
            "score": 80, "complete": False, "review_reason": "缺少規則表", "repair": source,
            "generation_eligible": True, "sampling_eligible": True, **fields}


def views(reads, ideas, files, repairs):
    common = {"generation_service": RUNNING, "expected": EXPECTED, "repairs": repairs}
    reads["/api/inbox"] = {**common, "ideas": ideas, "unparsed_sources": files, "marks": {},
                           "scanned_at": "2026-12-01T00:00:00Z"}
    reads["/api/inbox/plan"] = {**common, "plan": None, "last": None}
    reads["/api/inbox/drop"] = {"enabled": False}


def open_review(page):
    page.goto(ORIGIN + "/#/inbox")
    root = page.locator(".inbox-page")
    root.get_by_role("button", name="原稿待核實").click()
    return root


@pytest.mark.parametrize("width", [1280, 390, 320])
def test_single_repair_refreshes_the_catalog_and_leaves_generation_to_the_user(console, width):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    page.set_viewport_size({"width": width, "height": 844})
    name = "東京開盤的回調規則" + "OriginalMomentum" * 25
    first = idea("one", name, repair(1))
    other = idea("other", "既有可轉換想法", None, complete=True, review_reason="")
    # A repaired source can remain ineligible, for example when it requires external data.
    others = [other, {**other, "key": "blocked", "name": "需持倉資料", "blocked": True, "repaired": True},
              {**other, "key": "skip", "name": "已標記不做", "mark": "skip", "repaired": True}]
    files = [{"path": "收件/" + ("資料夾/" * 8) + f"{n}-" + "LongOriginal" * 15 + ".md",
              "reason": "未找到想法清單或正文", "repair": repair(n)} for n in range(2, 11)]
    views(reads, [first, *others], files, snapshot("initial"))
    reads["/api/inbox/idea"] = {**first, "path": "原稿.md", "preview": "原稿內容", "dups": [],
                                "score_parts": [], "missing": []}
    root = open_review(page)
    repaired = root.get_by_role("button", name="查看已整理")
    expect(repaired).to_be_hidden()
    rows = root.locator(".inbox-table tbody tr")
    expect(rows.get_by_role("checkbox")).to_be_disabled()
    expect(root.get_by_role("checkbox", name="選取本頁所有想法")).to_be_disabled()
    root.get_by_text("另有 9 份原稿讀不到想法").click()
    raw = root.locator(".inbox-review-file")
    expect(raw).to_have_count(9)
    for container, title in [(rows, ".inbox-title"), (raw.first, "strong")]:
        expect(container.get_by_role("button", name="交給 Codex 整理")).to_be_enabled()
        assert container.evaluate("""(row, selector) => {
          const name = row.querySelector(selector).getBoundingClientRect();
          const action = row.querySelector('.inbox-repair-control button').getBoundingClientRect();
          return action.left >= 0 && action.right <= innerWidth && name.width > 0 && action.width > 0 &&
            (action.left >= name.right || action.right <= name.left || action.top >= name.bottom || action.bottom <= name.top);
        }""", title)
    assert root.evaluate("e => e.scrollWidth <= e.clientWidth")

    rows.get_by_role("button", name=name).click()
    dialog = root.get_by_role("dialog")
    submit = dialog.get_by_role("button", name="交給 Codex 整理")
    expect(submit).to_be_enabled()
    queued = snapshot("accepted", queued=1)
    views(reads, [{**first, "repair": repair(1, "queued")}, *others], files, queued)
    replies[ENDPOINT] = {"accepted": 1, "skipped": 0, "repairs": queued}
    submit.click()
    expect(dialog).to_be_hidden()
    expect(rows.get_by_role("button", name="已排隊整理")).to_be_disabled()
    expect(root.get_by_text("已將 1 份原稿排入整理")).to_be_visible()
    expect(raw.first).to_be_visible()

    views(reads, [{**first, "repair": repair(1, "running")}, *others], files, snapshot("working", running=1))
    page.clock.fast_forward(4100)
    expect(rows.get_by_role("button", name="Codex 整理中")).to_be_disabled()
    expect(root.locator(".inbox-repair-status")).to_have_text("Codex 正在整理 1 份原稿")
    ready = {**first, "complete": True, "review_reason": "", "repaired": True, "repair": None}
    views(reads, [ready, *others], files, snapshot("finished", last={"state": "done", "message": "原稿核對通過"}))
    page.clock.fast_forward(4100)
    expect(rows).to_have_count(0)
    expect(root.locator(".inbox-repair-status")).to_contain_text("原稿核對通過")
    root.get_by_role("searchbox", name="搜尋想法").fill("未解析")
    repaired.click()
    expect(root.get_by_role("searchbox", name="搜尋想法")).to_have_value("")
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text(name)
    expect(rows.get_by_role("checkbox")).to_be_enabled()
    expect(rows.get_by_role("checkbox")).not_to_be_checked()
    expect(root.locator(".inbox-selection")).to_be_hidden()
    root.get_by_role("button", name="可轉換").click()
    expect(rows).to_have_count(2)
    expect(rows.filter(has_text=name)).to_have_count(1)
    assert writes == [(ENDPOINT, {"ids": [first["repair"]["id"]], "expected": EXPECTED})]


def test_filtered_batch_counts_distinct_files_across_pages_and_requires_confirmation(console):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    ideas = [idea(f"variant-{n}", f"甲組變體 {n}", repair(1)) for n in range(30)]
    ideas += [idea("last-page", "甲組主想法", repair(2), score=20),
              idea("other", "乙組主想法", repair(4), symbol="AUDUSD")]
    files = [{"path": "甲組待核實.md", "reason": "缺少清單", "repair": repair(3)},
             {"path": "乙組待核實.md", "reason": "缺少清單", "repair": repair(5)},
             {"path": "甲組補件.md", "reason": "缺少正文", "repair": repair(6, "manual", "原稿截斷")}]
    views(reads, ideas, files, snapshot("initial"))
    root = open_review(page)
    root.get_by_role("searchbox", name="搜尋想法").fill("甲組")
    expect(root.get_by_text("第 1 / 2 頁")).to_be_visible()
    batch = root.get_by_role("button", name="整理篩選內 3 份原稿")
    expect(batch).to_be_enabled()
    root.get_by_role("combobox", name="品種", exact=True).select_option("EURUSD")
    expect(root.get_by_role("button", name="整理篩選內 2 份原稿")).to_be_enabled()
    expect(root.locator(".inbox-reviews details")).to_be_hidden()
    root.get_by_role("combobox", name="品種", exact=True).select_option("all")
    messages = []

    def cancel(dialog):
        messages.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", cancel)
    batch.click()
    assert len(messages) == 1 and "3 份原稿" in messages[0] and "Codex 額度" in messages[0]
    assert not writes
    queued = snapshot("submitted", queued=3)
    replies[ENDPOINT] = {"accepted": 3, "skipped": 0, "repairs": queued}
    views(reads, [{**item, "repair": {**item["repair"], "state": "queued"}} if "甲組" in item["name"] else item
                  for item in ideas], [{**files[0], "repair": repair(3, "queued")}, *files[1:]], queued)
    page.once("dialog", lambda dialog: dialog.accept())
    batch.click()
    expect(root.get_by_text("已將 3 份原稿排入整理")).to_be_visible()
    assert writes == [(ENDPOINT, {"ids": [repair(n)["id"] for n in (1, 2, 3)], "expected": EXPECTED})]


def test_unparsed_repair_shows_failure_blocks_offline_and_explains_manual_result(console):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    failed = {"path": "未解析.md", "reason": "未找到想法清單", "repair": repair(1, "failed", "Codex 上次執行逾時")}
    other = {"path": "需人工檢查.docx", "reason": "未找到想法清單", "repair": repair(2, "unavailable", "請提供 Markdown 原稿")}
    views(reads, [], [failed, other], snapshot("failed", last={"state": "failed", "message": "Codex 上次執行逾時"}))
    root = open_review(page)
    root.get_by_text("另有 2 份原稿讀不到想法").click()
    file = root.locator(".inbox-review-file").filter(has_text="未解析.md")
    again = file.get_by_role("button", name="重試 Codex 整理")
    expect(again).to_be_enabled()
    expect(file.get_by_text("Codex 上次執行逾時")).to_be_visible()
    expect(root.get_by_role("button", name="暫不可整理")).to_be_disabled()
    reads["/api/inbox/plan"] = (503, {"error": "服務未連線"})
    page.clock.fast_forward(4100)
    expect(root.locator(".inbox-repair-status")).to_have_text("原稿整理狀態待確認")
    expect(again).to_be_disabled()
    expect(root.get_by_role("button", name="整理篩選內 1 份原稿")).to_be_disabled()
    again.evaluate("button => button.click()")
    assert not writes

    views(reads, [], [failed, other], snapshot("failed", last={"state": "failed", "message": "Codex 上次執行逾時"}))
    page.clock.fast_forward(4100)
    expect(again).to_be_enabled()
    replies[ENDPOINT] = (409, {"error": "原稿已更換，請重新核對"})
    again.click()
    expect(root.get_by_text("原稿已更換，請重新核對")).to_be_visible()
    expect(again).to_be_enabled()
    note = "原稿缺少策略正文"
    manual = snapshot("manual", last={"state": "manual", "message": note})
    views(reads, [], [{**failed, "repair": repair(1, "manual", note)}, other], manual)
    replies[ENDPOINT] = {"accepted": 1, "skipped": 0, "repairs": manual}
    again.click()
    expect(file.get_by_role("button", name="需人工補原稿")).to_be_disabled()
    expect(file).to_contain_text(note)
    expect(file).to_contain_text("補齊原稿後點「掃描收件」")
    expect(root.locator(".inbox-repair-status")).to_contain_text(note)
    assert writes == [(ENDPOINT, {"ids": [repair(1)["id"]], "expected": EXPECTED})] * 2


def test_large_batch_honours_api_limit_and_shows_partial_acceptance(console):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    files = [{"path": f"研究 {n}.md", "reason": "缺少規則表", "repair": repair(n)} for n in range(1, 104)]
    views(reads, [], files, snapshot("initial"))
    root = open_review(page)
    queued = snapshot("first-100", queued=100)

    def accept_first_batch(route):
        writes.append((ENDPOINT, route.request.post_data_json))
        if len(writes) == 1:
            updated = [{**item, "repair": {**item["repair"], "state": "queued"}} for item in files[:100]]
            views(reads, [], [*updated, *files[100:]], queued)
            return route.fulfill(json={"accepted": 100, "skipped": 0, "repairs": queued})
        return route.fulfill(status=503, json={"error": "服務重新啟動中"})

    page.route(ORIGIN + ENDPOINT, accept_first_batch)
    page.once("dialog", lambda dialog: dialog.accept())
    root.get_by_role("button", name="整理篩選內 103 份原稿").click()
    expect(root.locator(".error")).to_contain_text("已排入 100 份")
    expect(root.locator(".error")).to_contain_text("服務重新啟動中")
    expect(root.get_by_role("button", name="整理篩選內 3 份原稿")).to_be_enabled()
    assert writes == [(ENDPOINT, {"ids": [item["repair"]["id"] for item in batch], "expected": EXPECTED})
                      for batch in [files[:100], files[100:]]]


def test_only_waiting_repairs_can_be_cancelled_at_the_reviewed_revision(console):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    working = idea("working", "正在整理的想法", repair(1, "running"))
    files = [{"path": f"{n}.md", "reason": "缺少清單", "repair": repair(n, "queued")} for n in [2, 3]]
    views(reads, [working], files, snapshot("two-waiting", queued=2, running=1))
    page.goto(ORIGIN + "/#/inbox")
    root = page.locator(".inbox-page")
    cancel = root.get_by_role("button", name="取消等候")
    expect(cancel).to_be_hidden()
    root.get_by_role("button", name="原稿待核實").click()
    expect(cancel).to_be_enabled()
    messages = []

    def dismiss(dialog):
        messages.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", dismiss)
    cancel.click()
    assert len(messages) == 1 and "2 份原稿" in messages[0] and "正在整理的原稿會繼續" in messages[0]
    assert not writes
    current_plan = reads["/api/inbox/plan"]
    reads["/api/inbox/plan"] = {**current_plan, "expected": None, "generation_service": {"state": "stale"}}
    page.clock.fast_forward(4100)
    expect(cancel).to_be_disabled()
    cancel.evaluate("button => button.click()")
    reads["/api/inbox/plan"] = current_plan
    page.clock.fast_forward(4100)
    expect(cancel).to_be_enabled()

    path = ENDPOINT + "/cancel"
    files[0] = {**files[0], "repair": repair(2, "manual", "需補正文")}
    views(reads, [working], files, snapshot("one-waiting", queued=1, running=1))
    replies[path] = (409, {"error": "等候清單已更新"})
    page.once("dialog", lambda dialog: dialog.accept())
    cancel.click()
    expect(root.get_by_text("等候清單已更新")).to_be_visible()
    expect(cancel).to_be_enabled()
    files[1] = {**files[1], "repair": repair(3)}
    active = snapshot("running-only", running=1)
    views(reads, [working], files, active)
    replies[path] = {"cancelled": 1, "repairs": active}
    page.once("dialog", lambda dialog: dialog.accept())
    cancel.click()
    expect(root.get_by_text("已取消 1 份原稿的等候")).to_be_visible()
    expect(cancel).to_be_hidden()
    expect(root.get_by_role("button", name="Codex 整理中")).to_be_disabled()
    root.get_by_text("另有 2 份原稿讀不到想法").click()
    expect(root.locator(".inbox-review-file").filter(has_text="3.md").get_by_role("button", name="交給 Codex 整理")).to_be_enabled()
    assert writes == [(path, {"revision": revision, "expected": EXPECTED}) for revision in ["two-waiting", "one-waiting"]]
