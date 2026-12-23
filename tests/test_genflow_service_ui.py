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


@pytest.mark.parametrize(("width", "auto_freeze"), [(390, True), (1280, False)])
def test_freeze_detail_follows_the_queue_failure_and_current_version(console, width, auto_freeze):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    page.set_viewport_size({"width": width, "height": 844})
    code = "yt_verification_2026_eurusd_momentum_system_i01"
    path = "/api/gen/" + code
    pending_posts = []

    def hold_post(route):
        writes.append((path + "/freeze", route.request.post_data_json))
        pending_posts.append(route)

    def detail(state, label, revision, **fields):
        expected = {"owner": "service-a", "queue": QUEUE, "plan": IDLE,
                    "tasks": {code: {"state": state, "step": "freeze", "revision": revision}}}
        return {"code": code, "name": "歐元兌美元的規則與倉位確認", "symbol": "EURUSD", "state": state,
                "state_label": label, "auto_freeze": auto_freeze, "expected": expected, "generation_service": RUNNING,
                "actions": {"freeze": state == "freezable", "cancel": state in ("queued", "running"),
                            "screen_hint": state == "frozen"}, **fields}

    initial = reads[path] = detail("freezable", "可凍結", "before")
    page.route(ORIGIN + path + "/freeze", hold_post)
    page.goto(ORIGIN + "/#/gen/" + code)
    main = page.locator("main")
    state = main.locator(".gen-state")
    freeze = main.get_by_role("button", name="凍結", exact=True)
    setting = "自動凍結已開啟" if auto_freeze else "自動凍結已關閉"
    expect(main.get_by_text(setting if auto_freeze else setting + "，等待手動凍結", exact=True)).to_be_visible()
    page.once("dialog", lambda dialog: dialog.dismiss())
    freeze.click()
    assert not writes
    page.once("dialog", lambda dialog: dialog.accept())
    freeze.click()
    sending = main.get_by_role("button", name="正在送出凍結…")
    expect(sending).to_be_disabled()
    page.clock.fast_forward(15100)
    expect(sending).to_be_disabled()
    sending.evaluate("(button) => button.click()")
    assert writes == [(path + "/freeze", {"expected": initial["expected"]})]

    pending_reads = []
    page.route(ORIGIN + path, lambda route: pending_reads.append(route), times=1)
    pending_posts.pop().fulfill(json={"ok": True})
    checking = main.get_by_role("button", name="正在確認凍結狀態…")
    expect(checking).to_be_disabled()
    checking.evaluate("(button) => button.click()")
    pending_reads.pop().fulfill(json=detail("queued", "排隊中", "queued"))
    expect(state).to_have_text("凍結排隊中")
    expect(freeze).to_have_count(0)
    expect(main.get_by_role("button", name="取消", exact=True)).to_be_enabled()
    reads[path] = detail("running", "凍結中", "running")
    page.clock.fast_forward(3100)
    expect(state).to_have_text("凍結中")

    reason = "不能凍結：目前的校驗記錄已過期，請重新校驗。"
    history = [{"n": 3, "step": "freeze", "message": reason, "finished": "2026-12-15T00:00:00Z"}]
    failed = reads[path] = detail("freezable", "可凍結", "failed", state_note=reason, steps=history)
    page.clock.fast_forward(3100)
    expect(state).to_have_text("凍結未完成")
    expect(main.locator("p").filter(has_text=reason)).to_be_visible()
    expect(main.locator("div.ok")).to_have_count(0)
    expect(freeze).to_be_enabled()

    page.once("dialog", lambda dialog: dialog.accept())
    freeze.click()
    expect(sending).to_be_disabled()
    current = "已凍結 v1，沿用原版本。"
    duplicate = "不能凍結：已經凍結為 v1，文件沒有改動，不需要重複凍結。"
    reads[path] = detail("frozen", "已凍結", "done", state_note=current, steps=[{**history[0], "message": duplicate}],
                         formal_progress={"version": 1, "group": "screen", "label": "已選參，待正式篩選",
                                          "action": "查看篩選", "href": "#/screen/" + code},
                         current_phase="verify", live={"step": "freeze"})
    pending_posts.pop().fulfill(json={"ok": True, "already_frozen": True, "version": 1})
    expect(main.locator(".gen-screen-next h3")).to_have_text("v1 · 已選參，待正式篩選")
    expect(state).to_have_count(0)
    expect(main.get_by_text(current, exact=True)).to_be_hidden()
    expect(main.get_by_text(setting, exact=True)).to_be_hidden()
    expect(freeze).to_have_count(0)
    expect(main.get_by_text(duplicate, exact=True)).to_be_hidden()
    expect(main.get_by_text("正在凍結", exact=False)).to_have_count(0)
    expect(main.locator("div.ok")).to_have_count(0)
    expect(main.get_by_role("link", name="查看篩選", exact=True)).to_be_visible()
    assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")
    main.get_by_text("歷次生成步驟", exact=True).click()
    expect(main.get_by_text("已凍結", exact=True)).to_be_visible()
    expect(main.get_by_text(current, exact=True)).to_be_visible()
    expect(main.get_by_text(setting, exact=True)).to_be_visible()
    expect(main.get_by_text(duplicate, exact=True)).to_be_visible()
    reads[path] = {**reads[path], "formal_progress": {"version": 1, "group": "other", "subgroup": "淘汰",
                   "label": "首批調優未通過", "reason": "首批未找到符合條件的參數高原。",
                   "href": "#/screen/" + code + "?view=tuning", "action": "查看調優紀錄"}}
    page.clock.fast_forward(15100)
    expect(main.locator(".gen-screen-next h3")).to_have_text("v1 · 已淘汰 · 首批調優未通過")
    assert main.locator(".gen-screen-next").evaluate(
        "(node) => node.getBoundingClientRect().bottom <= document.querySelector('.gen-records').getBoundingClientRect().top")
    expect(main.get_by_role("link", name="查看調優紀錄")).to_have_attribute("href", "#/screen/" + code + "?view=tuning")
    expect(main.get_by_role("link", name="查看篩選", exact=True)).to_have_count(0)
    expect(main.get_by_text(duplicate, exact=True)).to_be_visible()
    assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")
    assert writes == [(path + "/freeze", {"expected": view["expected"]}) for view in (initial, failed)]


def test_frozen_generation_progress_refreshes_independently_and_keeps_history():
    run_dom("common.js", "gen.js", code=r'''
FX.setTitle = () => {};
const detail = {code: "alpha", state: "frozen", state_label: "已凍結", state_note: "生成已完成 v1",
  updated: "2026-12-15T00:00:00Z", actions: {screen_hint: "python -m fx screen alpha"},
  expected: {owner: "service-a", tasks: {alpha: {revision: "same"}}}, generation_service: {state: "running", available: true},
  steps: [{n: 1, step: "freeze", message: "第一次凍結紀錄"}]};
const tune = {version: 1, group: "tune", label: "首輪網格調優", href: "#/screen/alpha?view=tuning", action: "查看正式調優"};
let progress = tune, offline = false;
const reads = [];
FX.get = async (path) => {
  reads.push(path);
  if (offline) throw new Error("生成服務中斷");
  return {...detail, formal_progress: progress};
};
FX.post = () => { throw new Error("navigation must be read-only"); };
const view = FX.views.gen(main, "alpha");
await flush();
const card = () => main.querySelector(".gen-screen-next");
const link = () => card().querySelector("a");
const history = () => main.querySelector('[data-refresh-key="gen-frozen-steps"]');
assert.ok(text(card()).includes("v1 · 首輪網格調優"));
assert.equal(link().getAttribute("href"), tune.href);
assert.equal(history().open, false);
history().open = true;
progress = {...tune, group: "other", subgroup: "淘汰", label: "首批調優未通過", reason: "首批未找到符合條件的參數高原。",
  action: "查看調優紀錄"};
await advance(15000);
assert.ok(text(card()).includes("已淘汰") && text(card()).includes("參數高原"));
assert.equal(text(link()), "查看調優紀錄");
assert.ok(history().open && text(history()).includes("第一次凍結紀錄") && text(main).includes("生成已完成 v1"));
progress = {version: 2, group: "screen", label: "已選參，待正式篩選", href: "#/screen/alpha", action: "查看篩選"};
await advance(15000);
assert.ok(text(card()).includes("v2 · 已選參，待正式篩選"));
assert.equal(link().getAttribute("href"), "#/screen/alpha");
offline = true;
await advance(15000);
assert.ok(text(card()).includes("待確認") && !text(card()).includes("待正式篩選"));
offline = false;
for (const unknown of [null, {...tune, version: null}, {...tune, group: "future"},
                       {...tune, group: "other", subgroup: "舊版", label: "舊版篩選", action: "查看舊版紀錄"}]) {
  progress = unknown;
  await advance(15000);
  assert.ok(text(card()).includes("待確認") && !text(card()).includes("待正式篩選"));
}
assert.ok(reads.every((path) => path === "/api/gen/alpha") && reads.length === 8);
view.destroy();
''')


def test_freeze_rejection_waits_for_a_confirmed_detail_after_service_loss():
    run_dom("common.js", "gen.js", code=r'''
FX.setTitle = () => {};
let detail = { code: "alpha", state: "freezable", state_label: "可凍結", auto_freeze: false,
  actions: {freeze: true}, expected: {owner: "service-a", tasks: {alpha: {revision: "a"}}},
  generation_service: {available: true, state: "running"} };
const disconnected = Object.assign(new Error("生成服務暫時無法連線"), {status: 503});
let offline = false;
FX.get = async () => { if (offline) throw disconnected; return detail; };
let submissions = 0;
FX.post = async () => { ++submissions; offline = true; throw new Error("凍結要求的送出結果待確認"); };
const view = FX.views.gen(main, "alpha");
await flush();
const freeze = () => findText(main, "button", "凍結");
freeze().click();
await flush();
assert.ok(text(main).includes("凍結要求的送出結果待確認"));
assert.ok(text(main).includes("生成詳情讀取失敗"));
assert.equal(freeze().disabled, true);
freeze().click();
assert.equal(submissions, 1);
offline = false;
detail = {...detail, state: "frozen", state_label: "已凍結", state_note: "已凍結 v1", actions: {freeze: false}};
await advance(15000);
assert.ok(text(main).includes("已凍結 v1"));
assert.ok(!text(main).includes("送出結果待確認") && !text(main).includes("讀取失敗"));
assert.equal(freeze(), undefined);
view.destroy();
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
    expect(cancel).to_be_hidden()
    expect(main.get_by_role("button", name="取消所選", include_hidden=True)).to_be_disabled()
    assert writes == [("/api/gen/cancel", {"codes": ["alpha"],
                                          "expected": {**expected, "tasks": {"alpha": versions["alpha"]}}})]


@pytest.mark.parametrize("width", [320, 768, 1024, 1920])
def test_gen_settings_and_import_fit_together_with_long_file_names(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    page.set_viewport_size({"width": width, "height": 900})
    data = gen_list([{"code": "old", "state": "frozen", "name": "完成", "state_label": "已凍結"}],
                    {"owner": "service-a", "plan": IDLE, "queue": QUEUE, "tasks": {}})
    agent = {"name": "Codex · GPT-6.3 Astra", "provider": "codex", "model": "gpt-6.3-astra"}
    data["settings"] = {**SETTINGS, "agents": {"astra": agent, "old": {**agent, "name": "已下線", "available": False}},
                        "agent_roles": {"sheet": "astra", "impl": "astra", "review": "old"}}
    reads["/api/gen"] = data
    page.goto(ORIGIN + "/#/gen")
    main = page.locator("main")
    main.get_by_role("button", name="生成設定").click()
    main.get_by_role("button", name="導入思路說明").click()
    form = main.locator(".gen-import")
    expect(form).to_be_visible()
    expect(main.get_by_label("規則單 Agent").locator("option:checked")).to_have_js_property("label", agent["name"])
    expect(main.get_by_label("抽查 Agent").locator("option:checked")).to_contain_text("不可用")
    settings, panel = main.locator(".gen-settings").bounding_box(), form.bounding_box()
    assert panel["y"] >= settings["y"] + settings["height"] + 12
    assert (panel["x"], panel["width"]) == (settings["x"], settings["width"])
    drop, paste = form.locator(".gen-drop").bounding_box(), form.locator(".gen-paste").bounding_box()
    if width >= 1024:
        assert drop["x"] + drop["width"] < paste["x"]
        assert (drop["y"], drop["height"]) == (paste["y"], paste["height"])
    else:
        assert drop["y"] + drop["height"] < paste["y"]

    with page.expect_file_chooser() as chooser:
        form.get_by_role("button", name="選擇檔案").press("Enter")
    chooser.value.set_files([{"name": "strategy_" * 18 + ".md", "mimeType": "text/markdown", "buffer": b"data"},
                             {"name": "空檔.txt", "mimeType": "text/plain", "buffer": b""}])
    expect(form.get_by_text("內容是空的")).to_be_visible()
    form.get_by_label("貼上策略思路").fill("第二份思路")
    form.get_by_role("button", name="加入粘貼的文字").click()
    expect(form.locator(".gen-item")).to_have_count(3)
    expect(form.get_by_role("checkbox")).not_to_be_checked()
    submit = form.get_by_role("button", name="導入", exact=True)
    expect(submit).to_be_enabled()
    action = submit.bounding_box()
    assert 0 < panel["x"] + panel["width"] - action["x"] - action["width"] <= 24
    assert main.locator(".gen-settings, .gen-import, .gen-item, .gen-file, .gen-import-submit").evaluate_all(
        "els => els.every(el => el.scrollWidth <= el.clientWidth + 1)")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    form.locator(".gen-item").filter(has_text="空檔").get_by_role("button", name="移除").click()
    expect(form.locator(".gen-item")).to_have_count(2)
    assert not writes


@pytest.mark.parametrize("width", [320, 1280])
def test_gen_import_surfaces_new_work_then_follows_the_job_without_revealing_history(console, width):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    page.set_viewport_size({"width": width, "height": 850})
    archived = {"code": "old", "name": "已完成的策略", "state": "frozen", "state_label": "已凍結"}
    imported = {"code": "alpha", "name": "新導入的策略", "state": "imported", "state_label": "已導入"}
    expected = {"owner": "service-a", "plan": IDLE, "queue": QUEUE, "tasks": {}}
    reads["/api/gen"] = gen_list([archived], expected)
    page.goto(ORIGIN + "/#/gen")
    main = page.locator("main")
    main.get_by_role("searchbox").fill("old")
    main.get_by_role("button", name="導入思路說明").click()
    main.locator(".gen-import textarea").fill("新策略")
    main.get_by_role("button", name="加入粘貼的文字").click()
    replies["/api/gen/import"] = {"results": [{"ok": True, "code": "alpha"}]}
    reads["/api/gen"] = gen_list([archived, imported], {**expected, "tasks": {"alpha": {"state": "imported"}}})
    main.get_by_role("button", name="導入", exact=True).click()
    expect(main.get_by_role("searchbox")).to_have_value("")
    expect(main.get_by_role("button", name=re.compile("待啟動"))).to_have_attribute("aria-pressed", "true")
    main.get_by_role("checkbox", name="選取 alpha").check()
    replies["/api/gen/start"] = {"results": {"alpha": {"ok": True}}}
    queued = {**imported, "state": "queued", "state_label": "排隊中"}
    reads["/api/gen"] = gen_list([archived, queued], {**expected, "tasks": {"alpha": {"state": "queued"}}})
    main.get_by_role("button", name="啟動／繼續所選").click()
    expect(main.get_by_role("button", name=re.compile("進行中"))).to_have_attribute("aria-pressed", "true")
    expect(main.get_by_text("排隊中", exact=True)).to_be_visible()
    expect(main.get_by_text("已加入隊列", exact=True)).to_be_visible()
    expect(main.get_by_role("checkbox", name="選取 alpha")).not_to_be_checked()
    expect(main.get_by_text("已完成的策略")).to_be_hidden()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert [path for path, _ in writes] == ["/api/gen/import", "/api/gen/start"]
    assert writes[-1][1]["codes"] == ["alpha"]


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_gen_attention_is_the_only_default_and_tracks_the_displayed_service_snapshot(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    page.set_viewport_size({"width": width, "height": 850})
    page.add_init_script("localStorage.setItem('fx.gen.tab', 'all')")
    ordinary = [{"code": state, "name": "例行作業" + state, "state": state, "state_label": state}
                for state in ("frozen", "cancelled", "skipped", "eliminated", "queued", "ai_pending", "running")]
    expected = {"owner": "source", "tasks": {}}
    reads["/api/gen"] = gen_list(ordinary, expected)
    page.goto(ORIGIN + "/#/gen")
    main = page.locator("main")
    expect(main.get_by_text("目前沒有需要處理的作業")).to_be_visible()
    expect(main.locator(".projection-card, .projection-metrics")).to_have_count(0)
    expect(main.locator("table.gen-table")).to_be_hidden()
    expect(main.locator(".gen-actions")).to_be_hidden()
    expect(main.locator("#gen-provider")).to_be_hidden()
    main.get_by_role("button", name="生成設定").click()
    expect(main.locator("#gen-provider")).to_be_visible()
    main.get_by_role("button", name="生成設定").click()
    pending = [
        {"code": "failed", "state": "impl_failed", "name": "LONG" * 55, "state_label": "實現未通過"},
        {"code": "review", "state": "freezable", "state_label": "可凍結", "actions": {"freeze": True}},
        {"code": "ruling", "state": "awaiting_ruling", "state_label": "等裁定"},
        {"code": "stale", "state": "running", "state_label": "運行中", "report_issue": "進度已過期"},
        {"code": "sizing", "state": "zero_trades", "state_label": "待優化", "sizing_review_candidate": True},
        {"code": "unknown", "state": None, "state_label": "未知"},
    ]
    reads["/api/gen"] = gen_list(ordinary + pending, expected)
    page.clock.fast_forward(3100)
    expect(main.get_by_text("6 項作業需要你處理")).to_be_visible()
    expect(main.locator("tbody tr:visible")).to_have_count(6)
    expect(main.get_by_text("進度已過期")).to_be_visible()
    expect(main.get_by_role("link", name="去裁定")).to_have_attribute("href", "#/gen/ruling")
    expect(main.get_by_role("link", name="查看原因")).to_have_attribute("href", "#/gen/failed")
    expect(main.get_by_text("例行作業frozen")).to_be_hidden()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert main.locator(".table-wrap").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    main.get_by_role("button", name=re.compile("進行中")).click()
    expect(main.get_by_text("例行作業running")).to_be_visible()
    main.get_by_role("combobox", name="其他分類").select_option("frozen")
    expect(main.get_by_text("例行作業frozen")).to_be_visible()
    pending[1]["last_step_label"] = "凍結"
    page.clock.fast_forward(3100)
    main.get_by_role("combobox", name="其他分類").select_option("failed")
    expect(main.get_by_text("凍結未完成", exact=True)).to_be_visible()
    expect(main.locator('a.gen-open[href="#/gen/review"]')).to_have_text("查看原因")
    main.get_by_role("button", name="全部").click()
    expect(main.get_by_text("例行作業cancelled")).to_be_visible()
    reads["/api/gen"] = {**gen_list([], None), "generation_service": {"available": False, "state": "stale"}}
    page.clock.fast_forward(3100)
    expect(main.locator(".gen-conclusion")).to_be_empty()
    expect(main.get_by_text("生成服務的狀態已過期。")).to_be_visible()
    assert not writes


@pytest.mark.parametrize("width", [320, 1280])
def test_inbox_defaults_to_eligible_ideas_and_keeps_records_and_other_states_reachable(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    page.set_viewport_size({"width": width, "height": 844})
    page.add_init_script("localStorage.setItem('fx.inbox.conversion', 'all')")
    old = {"owner": "service-a", "plan": IDLE, "queue": QUEUE}
    current = {"generation_service": RUNNING, "expected": old}
    idea = {"key": "first", "name": "突破" * 180, "title": "影片甲", "type": "main", "tags": ["趨勢"],
            "score": 82, "symbol": "AUDUSD", "generation_eligible": True, "sampling_eligible": True}
    others = [
        {"key": "hold", "mark": "skip"}, {"key": "blocked", "blocked": True},
        {"key": "unknown", "sampling_eligible": None},
        {"key": "failed", "code": "bad", "conversion": {"outcome": "failed", "label": "校驗失敗"}},
        {"key": "wait", "code": "wait", "conversion": {"outcome": "running", "state": "awaiting_ruling"}},
        {"key": "skip", "code": "skip", "conversion": {"outcome": "failed", "state": "skipped", "label": "已跳過"}},
        {"key": "stop", "code": "stop", "conversion": {"outcome": "failed", "state": "cancelled", "label": "已取消"}},
    ]
    ideas = [idea] + [{**idea, "name": row["key"], "symbol": "EURUSD", **row} for row in others]
    counts = {"files": 6, "packet": 5, "groups": 2, "duplicates": 3, "empty": 1,
              "same_text_as_rep": 2, "different_text_from_rep": 1}
    reads["/api/inbox"] = {**current, "counts": counts, "ideas": ideas, "marks": {"skip": "不做"},
                           "symbols": ["EURUSD", "AUDUSD"], "screen_list": [], "max_parallel": 1}
    reads["/api/inbox/idea"] = {**idea, "preview": "來源預覽", "path": "first.md", "missing": [], "score_parts": [],
                                "dups": [{"rel": "old.md", "same_content": False}]}
    reads["/api/inbox/drop"] = {"drop_dir": "/test/drop", "recent": []}
    reads["/api/inbox/plan"] = {**current, "plan": None, "last": {
        "id": "old-plan", "state": "cancelled", "total": 1, "counts": {"cancelled": 1},
        "items": [{"key": "stop", "status_label": "已取消"}]}}
    reads["/api/gen"] = gen_list([], {**old, "tasks": {}})
    page.goto(ORIGIN + "/#/inbox")
    root = page.locator(".inbox-page")
    rows = root.locator(".inbox-table tbody tr")
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text("AUDUSD")
    expect(root.locator(".inbox-selection")).to_be_hidden()
    expect(root.locator(".inbox-records")).to_be_hidden()
    expect(root.locator(".inbox-filters")).to_be_hidden()
    assert not any(s in root.inner_text() for s in ("來源檔案", "可轉換度", "/test/drop", "上次轉換計劃", "生成工具"))
    title = rows.locator(".inbox-title")
    assert title.evaluate("e => e.clientHeight <= 2 * parseFloat(getComputedStyle(e).lineHeight) + 1")
    assert root.evaluate("e => e.scrollWidth <= e.clientWidth")
    title.click()
    dialog = page.get_by_role("dialog", name="策略想法詳情")
    expect(dialog.get_by_text("來源預覽", exact=True)).to_be_visible()
    expect(dialog.get_by_text("old.md（文字不同）")).to_be_hidden()
    dialog.get_by_text("來源檔案與可轉換度").click()
    expect(dialog.get_by_text("old.md（文字不同）")).to_be_visible()
    dialog.get_by_role("button", name="關閉").click()
    records = root.get_by_role("button", name="收件紀錄")
    records.click()
    expect(root.locator(".inbox-source-summary")).to_contain_text("2 份文字相同，1 份文字不同")
    expect(root.get_by_text("上次轉換計劃")).to_be_visible()
    assert root.evaluate("e => e.scrollWidth <= e.clientWidth")
    records.click()
    rows.get_by_role("checkbox").check()
    root.get_by_role("button", name="需處理").click()
    expect(rows).to_have_count(2)
    expect(root.locator(".inbox-selection")).to_contain_text("含本頁外 1 個")
    expect(rows.filter(has_text="待裁定").get_by_role("checkbox")).to_be_disabled()
    root.get_by_role("button", name="全部").click()
    expect(rows).to_have_count(len(ideas))
    expect(rows.filter(has_text="生成資格待確認").get_by_role("checkbox")).to_be_disabled()
    root.get_by_role("button", name="篩選", exact=True).click()
    root.get_by_label("篩選轉換狀態").select_option("stopped")
    expect(rows).to_have_count(2)
    root.get_by_role("checkbox", name="選取本頁所有想法").check()
    expect(root.locator(".inbox-selection")).to_contain_text("可轉換 1 個")
    root.get_by_role("button", name="設定批量轉換").click()
    root.get_by_role("button", name="取消勾選").click()
    expect(root.get_by_role("button", name="開始轉換")).to_be_disabled()
    root.get_by_role("button", name="關閉設定").click()
    root.get_by_role("button", name="重設篩選").click()
    expect(rows).to_have_count(1)
    # 另一個視窗剛提交計劃，排隊的想法尚未寫入策略代號。
    reads["/api/inbox/plan"] = {**current, "plan": {
        "id": "new-plan", "state": "running", "total": 1, "counts": {"pending": 1},
        "items": [{"key": "first", "status": "pending", "status_label": "已排隊"}]}}
    page.clock.fast_forward(4100)
    expect(root.get_by_text("目前沒有可直接轉換的想法")).to_be_visible()
    root.get_by_label("篩選轉換狀態").select_option("running")
    expect(rows).to_have_count(1)
    expect(rows.get_by_role("checkbox")).to_be_disabled()
    expect(rows).to_contain_text("排隊中")
    assert writes == []


@pytest.mark.parametrize("width", [320, 1280])
def test_inbox_source_review_separates_unreadable_files_and_blocks_unsafe_selections(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    page.set_viewport_size({"width": width, "height": 844})
    valid = {"key": "first", "name": "回調入場", "symbol": "EURUSD", "tags": [], "type": "main",
             "score": 95, "complete": True, "generation_eligible": True, "sampling_eligible": True}
    # Even a stale eligible flag must not override a failed structure check.
    invalid = {**valid, "key": "second", "name": "需補正文", "complete": False, "review_reason": "缺少規則表"}
    reads["/api/inbox"] = {"ideas": [valid, invalid], "unparsed_sources": [
        {"path": "收件/" + "folder/" * 30 + "bad.docx", "reason": "未找到想法清單或正文"}]}
    reads["/api/inbox/drop"] = {"enabled": False}
    reads["/api/inbox/plan"] = {"plan": None, "last": None}
    reads["/api/inbox/idea"] = {**valid, "dups": [], "score_parts": [], "missing": [], "preview": "預覽文字",
                                "source_check": {"idea_id": "I01", "instruments": ["USDJPY"], "shared": True,
                                                 "rule_count": 7, "description": "只看本策略的規則。",
                                                 "counts": [{"name": "主想法", "declared": 3, "parsed": 3}]}}
    page.goto(ORIGIN + "/#/inbox")
    root = page.locator(".inbox-page")
    rows = root.locator(".inbox-table tbody tr")
    expect(rows).to_have_count(1)
    rows.get_by_role("button", name="回調入場").click()
    dialog = root.get_by_role("dialog")
    expect(dialog.get_by_text("原稿核對通過")).to_be_visible()
    expect(dialog.get_by_text("試跑品種不同")).to_be_visible()
    expect(dialog.locator(".inbox-source-check")).to_contain_text("USDJPY")
    expect(dialog.locator(".inbox-source-check")).to_contain_text("預設試跑 EURUSD")
    expect(dialog.get_by_text("預覽文字")).to_be_hidden()
    expect(dialog.locator(".inbox-counts")).to_be_hidden()
    dialog.get_by_text("來源檔案與可轉換度").click()
    expect(dialog.locator(".inbox-counts")).to_contain_text("本想法有 7 條規則")
    dialog.get_by_role("button", name="關閉").click()
    root.get_by_role("button", name="原稿待核實").click()
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text("缺少規則表")
    expect(rows.get_by_role("checkbox")).to_be_disabled()
    root.locator(".inbox-reviews summary").click()
    expect(root.get_by_text("bad.docx", exact=True)).to_be_visible()
    assert root.evaluate("e => e.scrollWidth <= e.clientWidth")
    root.get_by_role("button", name="全部").click()
    root.get_by_role("checkbox", name="選取本頁所有想法").check()
    expect(rows.filter(has_text="需補正文").get_by_role("checkbox")).not_to_be_checked()
    expect(root.locator(".inbox-selection")).to_contain_text("已選 1 個")
    assert writes == []


@pytest.mark.parametrize("width", [390, 1280])
def test_plan_keeps_its_id_and_the_tool_change_made_in_its_form(console, width):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    page.set_viewport_size({"width": width, "height": 844})
    old = {"owner": "service-a", "plan": IDLE, "queue": QUEUE}
    new = {**old, "queue": {**QUEUE, "provider": "claude"}}
    active = {**new, "plan": {"id": "plan-a", "state": "running", "quota": True}}
    idea = {"key": "first", "name": "第一個想法", "type": "main", "tags": [], "score": 10, "symbol": "EURUSD",
            "generation_eligible": True, "sampling_eligible": True}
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
    expect(page.get_by_text("plan-a", exact=True)).to_be_hidden()
    page.locator(".inbox-plan summary").click()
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
