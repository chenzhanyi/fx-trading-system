"""生成與收件控制項。瀏覽器的全部 HTTP 請求在記憶體攔截。"""
import mimetypes
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from m6_dom import run_dom


STATIC = Path(__file__).resolve().parents[1] / "src/fx/web/static"
ORIGIN = "http://generation.test"
RUNNING = {"state": "running", "available": True, "detail": "策略生成與收件服務運行中"}
SETTINGS = {"provider": "codex", "agents": {}, "agent_roles": {}, "effort": "low",
            "timeout_minutes": 5, "upload_max_kb": 256, "upload_max_files": 5}
QUEUE = {"paused": False, "provider": "codex", "roles": {}}
IDLE = {"id": None, "state": None, "last": None}


@pytest.fixture(scope="module")
def chromium():
    api = pytest.importorskip("playwright.sync_api")
    with api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(executable_path=os.environ.get("M5_CHROMIUM_EXECUTABLE"))
        except api.Error as exc:
            pytest.skip(f"無法啟動 Chromium：{exc}")
        yield browser
        browser.close()


@pytest.fixture
def console(chromium):
    page = chromium.new_page(reduced_motion="reduce")
    page.set_default_timeout(10000)
    reads, replies, writes, errors = {}, {}, [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))

    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname != "generation.test":
            return route.abort()
        if url.path.startswith("/api/"):
            if route.request.method == "POST":
                writes.append((url.path, route.request.post_data_json))
                reply = replies.get(url.path, {})
            else:
                reply = reads.get(url.path, {})
            status, payload = reply if isinstance(reply, tuple) else (200, reply)
            return route.fulfill(status=status, json=payload)
        if url.path != "/" and not url.path.startswith("/static/"):
            return route.fulfill(status=404)
        path = STATIC / ("index.html" if url.path == "/" else url.path.removeprefix("/static/"))
        if STATIC in path.resolve().parents and path.is_file():
            return route.fulfill(path=path, content_type=mimetypes.guess_type(path)[0])
        return route.fulfill(status=404)

    page.route("**/*", serve)
    page.clock.install()
    yield page, reads, replies, writes
    page.close()
    assert errors == []


def gen_list(rows, expected):
    return {"tasks": rows, "symbols": ["EURUSD"], "settings": SETTINGS, "queue": {"max_parallel": 2},
            "generation_service": RUNNING, "expected": expected}


def test_detail_keeps_an_unsent_ruling_but_requires_review_of_a_replaced_task():
    run_dom("common.js", "gen.js", code=r'''
FX.setTitle = () => {};
const service = {state: "running", available: true};
const expected = {owner: "first", tasks: {alpha: {state: "review_unclear", step: "review", revision: "a"}}};
let detail = { code: "alpha", name: "策略甲", state: "review_unclear", state_label: "待裁定",
  generation_service: service, expected, actions: {supplement: true}, steps: [] };
let failure = null;
FX.get = async () => { if (failure) throw failure; return detail; };
const posts = [];
FX.post = async (path, body) => { posts.push([path, body]); return {}; };
const page = FX.views.gen(main, "alpha");
await flush();
const field = () => main.querySelector('[data-focus-key="gen-supplement"]');
const button = () => findText(main, "button", "提交補充裁定");
field().value = "原任務的補充";
field().dispatchEvent(new Event("input"));
assert.equal(button().disabled, false);
failure = Object.assign(new Error("生成服務已停止"), {status:503});
await advance(15000);
assert.ok(text(main).includes("生成服務已停止"));
assert.equal(field().value, "原任務的補充");
assert.equal(button().disabled, true);
button().click();
assert.deepEqual(posts, []);
failure = null;
detail = {...detail, expected: {owner: "second", tasks: {alpha: {...expected.tasks.alpha, revision: "b"}}}};
await advance(15000);
assert.equal(field().value, "");
assert.ok(text(main).includes("原任務的補充"), "draft remains available to copy after replacement");
assert.equal(button().disabled, true);
field().value = "核對新任務後的補充";
field().dispatchEvent(new Event("input"));
button().click();
await flush();
assert.deepEqual(posts, [["/api/gen/alpha/ruling", {supplement:"核對新任務後的補充", expected:detail.expected}]]);
page.destroy();
''')


@pytest.mark.parametrize("width", [390, 1280])
def test_generation_controls_retain_work_and_only_cancel_the_displayed_step(console, width):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    page.set_viewport_size({"width": width, "height": 844})
    rows = [{"code": "alpha", "name": "待寫規則單", "state": "queued", "state_label": "排隊中"},
            {"code": "beta", "name": "上次的產物", "state": "interrupted", "state_label": "中斷待核實",
             "recovery_hold": True}]
    versions = {"alpha": {"state": "queued", "step": "sheet", "revision": "first"},
                "beta": {"state": "interrupted", "step": "impl", "revision": "held"}}
    expected = {"owner": "service-a", "plan": IDLE, "queue": QUEUE, "tasks": versions}
    reads["/api/gen"] = gen_list(rows, expected)
    page.goto(ORIGIN + "/#/gen")
    main = page.locator("main")
    main.get_by_role("button", name=re.compile("需要你處理")).click()
    expect(main.get_by_text("上次的產物", exact=True)).to_be_visible()
    expect(main.get_by_text("待寫規則單", exact=True)).to_be_hidden()
    main.get_by_role("button", name=re.compile("全部")).click()
    selected = main.get_by_role("row").filter(has_text="待寫規則單").get_by_role("checkbox")
    selected.check()
    cancel = main.get_by_role("button", name="取消所選")
    expect(cancel).to_be_enabled()
    main.get_by_text("導入思路說明", exact=True).click()
    draft = main.locator(".gen-import textarea")
    draft.fill("尚未送出的思路")
    main.get_by_role("button", name="加入粘貼的文字").click()
    submit = main.get_by_role("button", name="導入", exact=True)
    expect(submit).to_be_enabled()

    for state, detail in [("missing", "生成服務尚未啟動"), ("starting", "生成服務正在啟動"),
                          ("stopped", "生成服務已停止"), ("stale", "生成服務的狀態已過期"),
                          ("unavailable", "生成服務暫時無法連線")]:
        reads["/api/gen"] = {**gen_list([], None),
                             "generation_service": {"state": state, "available": False, "detail": detail}}
        page.clock.fast_forward(3100)
        expect(main.get_by_text(detail, exact=True)).to_be_visible()
        expect(selected).to_be_checked()
        expect(cancel).to_be_disabled()
        expect(submit).to_be_disabled()
        expect(main.locator("#gen-provider")).to_be_disabled()

    reads["/api/gen"] = gen_list(rows, expected)
    page.clock.fast_forward(3100)
    expect(cancel).to_be_enabled()
    expect(submit).to_be_enabled()
    assert not writes
    replies["/api/gen/cancel"] = (409, {"error": "工作狀態已改變，請重新查看後再操作"})
    reads["/api/gen"] = gen_list(rows, {**expected, "owner": "service-b"})
    page.once("dialog", lambda dialog: dialog.accept())
    cancel.click()
    expect(selected).not_to_be_checked()
    expect(cancel).to_be_disabled()
    assert writes == [("/api/gen/cancel", {"codes": ["alpha"],
                                          "expected": {**expected, "tasks": {"alpha": versions["alpha"]}}})]


@pytest.mark.parametrize("width", [390, 1280])
def test_plan_keeps_its_id_and_the_tool_change_made_in_its_form(console, width):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    page.set_viewport_size({"width": width, "height": 844})
    old = {"owner": "service-a", "plan": IDLE, "queue": QUEUE}
    new = {**old, "queue": {**QUEUE, "provider": "claude"}}
    active = {**new, "plan": {"id": "plan-a", "state": "running", "quota": True}}
    idea = {"key": "first", "name": "第一個想法", "type": "main", "tags": [], "score": 10, "symbol": "EURUSD"}
    reads["/api/inbox"] = {"counts": {}, "ideas": [idea], "marks": {}, "symbols": ["EURUSD"], "screen_list": [],
                           "max_parallel": 1, "generation_service": RUNNING, "expected": old}
    reads["/api/inbox/drop"] = {"enabled": False}
    reads["/api/inbox/plan"] = {"plan": None, "last": None, "generation_service": RUNNING, "expected": old}
    reads["/api/gen"] = gen_list([], {**old, "tasks": {}})
    page.goto(ORIGIN + "/#/inbox")
    page.get_by_role("checkbox", name="選取 第一個想法").check()
    page.get_by_role("button", name="設定批量轉換").click()
    provider = page.get_by_role("combobox", name="生成工具", exact=True)
    expect(provider).to_have_value("codex")
    reads["/api/gen"] = {**gen_list([], {**new, "tasks": {}}), "settings": {**SETTINGS, "provider": "claude"}}
    reads["/api/inbox/plan"] = {**reads["/api/inbox/plan"], "expected": new}
    replies["/api/gen/provider"] = {"expected": new}
    provider.select_option("claude")
    expect(page.get_by_text("已切換生成工具", exact=True)).to_be_visible()
    assert writes[-1] == ("/api/gen/provider", {"provider": "claude", "expected": {**old, "tasks": {}}})

    plan = {"id": "plan-a", "state": "running", "total": 1, "counts": {"pending": 1},
            "quota": {"active": True, "reason": "生成額度用盡"}, "settings": {},
            "items": [{"key": "first", "status_label": "等待額度恢復"}]}
    reads["/api/inbox/plan"] = {"plan": plan, "last": None, "generation_service": RUNNING, "expected": active}
    page.get_by_role("button", name="開始轉換").click()
    expect(page.get_by_text("已提交 1 個想法", exact=True)).to_be_visible()
    assert writes[-1][0] == "/api/inbox/plan"
    assert writes[-1][1]["keys"] == ["first"]
    assert writes[-1][1]["expected"] == new
    resume = page.get_by_role("button", name="繼續計劃")
    expect(resume).to_be_enabled()
    unavailable = {"available": False, "state": "stale", "detail": "生成服務的狀態已過期"}
    reads["/api/inbox/plan"] = {"plan": None, "last": None, "expected": None, "generation_service": unavailable}
    page.clock.fast_forward(4100)
    expect(page.get_by_text(unavailable["detail"])).to_be_visible()
    expect(page.get_by_text("plan-a", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="掃描收件")).to_be_disabled()
    expect(resume).to_be_disabled()
    reads["/api/inbox/plan"] = {"plan": plan, "last": None, "generation_service": RUNNING, "expected": active}
    page.clock.fast_forward(4100)
    expect(resume).to_be_enabled()
    # The service was replaced after the page read plan-a, before the operator clicked.
    replacement = {**active, "owner": "service-b", "plan": {**active["plan"], "id": "plan-b"}}
    reads["/api/inbox/plan"] = {"plan": {**plan, "id": "plan-b"}, "last": None,
                                "generation_service": RUNNING, "expected": replacement}
    replies["/api/inbox/plan/resume"] = (409, {"error": "計劃已更換"})
    resume.click()
    expect(page.get_by_text("plan-b", exact=True)).to_be_visible()
    assert writes[-1] == ("/api/inbox/plan/resume", {"expected": active})
    assert len(writes) == 3


def test_strategy_freeze_and_repair_send_the_state_shown_at_review(console):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    task = {"state": "freezable", "step": "review", "revision": "a"}
    expected = {"owner": "service-a", "tasks": {"alpha": task}, "queue": QUEUE, "plan": IDLE}
    detail = {"code": "alpha", "state": "freezable", "state_label": "可凍結", "updated": "2026-12-15T00:00:00Z",
              "actions": {"freeze": True}, "generation_service": RUNNING, "expected": expected}
    repair_expected = {**expected, "repair": "file-a"}
    reads["/api/strategies/alpha"] = {"code": "alpha", "name": "規則甲", "has_sheet": True,
                                      "screen": {"state": "none"}, "freeze": {"status": "unfrozen"},
                                      "gen": {"actions": {"freeze": True}, "state": detail["state"], "updated": detail["updated"]},
                                      "params": [], "samples": [], "runs": [], "freeze_history": [], "commands": []}
    reads["/api/gen/alpha"] = detail
    reads["/api/gen/alpha/repair"] = {"files": {"sheet": "原規則單", "impl": None}, "revision": "file-a",
                                      "frozen_version": None, "generation_service": RUNNING, "expected": repair_expected}
    page.goto(ORIGIN + "/#/strategies/alpha")
    freeze = page.get_by_role("button", name="凍結版本", exact=True)
    expect(freeze).to_be_enabled()
    expect(page.locator("#strategy-freeze-help")).to_contain_text("第二輪保留段驗證後，才會自動加入影子")
    reads["/api/gen/alpha"] = {**detail, "expected": {**expected, "owner": "service-b"}}
    replies["/api/gen/alpha/freeze"] = (409, {"error": "工作狀態已改變"})
    page.once("dialog", lambda dialog: dialog.accept())
    freeze.click()
    expect(freeze).to_be_disabled()
    assert writes == [("/api/gen/alpha/freeze", {"expected": expected})]

    page.get_by_role("button", name="手動修正").click()
    area = page.get_by_role("textbox", name="文件內容")
    area.fill("最新手寫草稿")
    replies["/api/gen/alpha/repair"] = (409, {"error": "工作狀態已改變"})
    save = page.get_by_role("button", name="確認並保存")
    save.click()
    expect(page.get_by_text("你的修改仍保留在編輯框中", exact=False)).to_be_visible()
    expect(area).to_have_value("最新手寫草稿")
    expect(save).to_be_disabled()
    assert writes[-1] == ("/api/gen/alpha/repair", {"revision": "file-a", "file": "sheet", "text": "最新手寫草稿",
                                                    "expected": repair_expected})
