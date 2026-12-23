"""Offline behavior checks for generation import controls and screen shortcuts."""
from pathlib import Path
import re

from m6_dom import run_dom


ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/fx/web/static"


def test_task_shortcut_is_navigation_only_and_fonts_are_local():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    common = (STATIC / "js/common.js").read_text(encoding="utf-8")
    screen = (STATIC / "js/screen.js").read_text(encoding="utf-8")
    css = "\n".join(path.read_text(encoding="utf-8") for path in STATIC.glob("*.css"))
    for external_font in ("fonts.googleapis.com", "fonts.gstatic.com", "Share Tech Mono"):
        assert external_font not in html + css
    assert not re.search(r"@import\s+(?:url\()?\s*['\"]?https?:", css, re.IGNORECASE)
    assert not re.search(r"url\(\s*['\"]?https?:", css, re.IGNORECASE)
    assert "只定位到清單" in common
    assert "--tune-only" in common and "--rerun" in common
    assert "不會消耗保留段或正式資料" in common
    assert "執行 CLI" in screen
    assert "只定位至清單" in screen


def test_screen_task_shortcut_points_to_read_only_task_list():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
FX.navCount = () => {};
const lamps = document.createElement("div"); lamps.id = "lamps"; document.body.appendChild(lamps);
const posts = [];
FX.get = async (path) => {
  if (path === "/api/screen") return { strategies: [] };
  if (path === "/api/screen/jobs") return { strategies: [], workers: [], jobs: [], summary: {} };
  if (path === "/api/screen/cache") return { symbols: [], jobs: [] };
  if (path === "/api/status") return { screen: { running: 1, queued: 2 } };
  throw new Error("unexpected GET " + path);
};
FX.post = async (...args) => { posts.push(args); return {}; };
const view = FX.views.screenList(main, new URLSearchParams("view=tasks"));
await flush();
assert.ok(text(main.querySelector("#screen-tasks")).includes("只定位到清單"));
await FX.refreshStatus();
const shortcut = lamps.querySelector('a[href="#/screen?view=tasks"]');
assert.ok(shortcut, "task shortcut navigates to task-list hash");
const hint = shortcut.getAttribute("title");
assert.ok(hint.includes("--tune-only") && hint.includes("--rerun"));
assert.ok(hint.includes("不會提交任務") && hint.includes("不會消耗保留段或正式資料"));
assert.deepEqual(posts, [], "opening task shortcut emits no write request");
view.destroy();
''')


def test_empty_and_valid_import_buttons_do_not_post_empty_payload():
    run_dom("common.js", "gen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const good = { settings: { provider: "codex", model: "model", effort: "low", timeout_minutes: 10,
  verify_timeout_minutes: 10, upload_max_kb: 512, upload_max_files: 5 },
  queue: { paused: false, max_parallel: 1 }, symbols: ["EURUSD"], tasks: [] };
FX.get = async (path) => { assert.equal(path, "/api/gen"); return good; };
const posts = [];
let resolveImport;
FX.post = (path, body) => { posts.push({ path, body }); return new Promise((resolve) => { resolveImport = resolve; }); };
const view = FX.views.genList(main);
await flush();
const paste = main.querySelector("textarea");
const add = findText(main, "button", "加入粘貼的文字");
const submit = findText(main, "button", "導入");
const status = main.querySelector('.gen-import [aria-live="polite"]');
assert.ok(add.disabled && submit.disabled, "empty controls are disabled");
assert.ok(text(status).includes("尚無可導入內容"), "empty state explains the required content");
add.click(); submit.click(); await flush();
assert.deepEqual(posts, [], "empty import emits no request");

const drop = main.querySelector(".gen-drop");
const badFile = new Event("drop", { bubbles: true });
badFile.dataTransfer = { files: [{ name: "notes.pdf", size: 10 }] };
drop.dispatchEvent(badFile);
assert.ok(submit.disabled && text(status).includes("沒有有效內容"), "invalid-only file remains blocked with a reason");

paste.value = "   \n ";
paste.dispatchEvent(new Event("input", { bubbles: true }));
assert.ok(add.disabled, "whitespace paste does not enable add");
paste.value = "valid strategy text";
paste.dispatchEvent(new Event("input", { bubbles: true }));
assert.ok(!add.disabled, "paste button enables for non-empty text");
add.click();
assert.ok(!submit.disabled && text(status).includes("1 份有效內容"), "valid item enables import and reports count");
submit.click();
assert.ok(submit.disabled && text(status).includes("正在送出"), "submit stays disabled and reports sending");
paste.value = "added during request"; paste.dispatchEvent(new Event("input", { bubbles: true })); add.click();
resolveImport({ results: [{ ok: true, code: "valid_code" }] });
await flush();
assert.equal(posts.length, 1);
assert.equal(posts[0].path, "/api/gen/import");
assert.equal(posts[0].body.items.length, 1);
assert.equal(posts[0].body.items[0].text, "valid strategy text");
assert.ok(!submit.disabled && text(status).includes("1 份有效內容"), "newly added content survives prior import completion");
view.destroy();
''')


def test_theme_change_keeps_generation_import_draft_and_staged_items():
    run_dom("common.js", "gen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const good = { settings: { provider: "codex", model: "model", effort: "low", timeout_minutes: 10,
  verify_timeout_minutes: 10, upload_max_kb: 512, upload_max_files: 5 },
  queue: { paused: false, max_parallel: 1 }, symbols: ["EURUSD"], tasks: [] };
FX.get = async () => good;
location.hash = "#/gen";
FX.route();
await flush();
const disclosure = main.querySelector(".gen-import");
const paste = main.querySelector("textarea");
paste.value = "staged strategy";
paste.dispatchEvent(new Event("input", { bubbles: true }));
findText(main, "button", "加入粘貼的文字").click();
const alias = main.querySelector(".gen-item input");
alias.value = "my_alias";
paste.value = "unsent second draft";
paste.dispatchEvent(new Event("input", { bubbles: true }));
disclosure.open = true;
FX.setTheme("light");
assert.equal(main.querySelector("textarea").value, "unsent second draft");
assert.equal(main.querySelector(".gen-item input").value, "my_alias");
assert.equal(main.querySelector(".gen-import").open, true);
assert.equal(main.querySelectorAll(".gen-item").length, 1);
assert.ok(text(main.querySelector(".gen-import")).includes("已準備 1 份有效內容"));
let submitted;
FX.post = (path, body) => { submitted = { path, body }; return new Promise(() => {}); };
findText(main, "button", "導入").click();
assert.equal(submitted.path, "/api/gen/import");
assert.equal(submitted.body.items[0].text, "staged strategy");
FX.route();
''')


def test_control_char_import_is_visible_and_never_posts_but_plain_text_does():
    run_dom("common.js", "gen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const good = { settings: { provider: "codex", model: "model", effort: "low", timeout_minutes: 10,
  verify_timeout_minutes: 10, upload_max_kb: 512, upload_max_files: 5 },
  queue: { paused: false, max_parallel: 1 }, symbols: ["EURUSD"], tasks: [] };
FX.get = async () => good;
const posts = [];
FX.post = async (path, body) => { posts.push({ path, body }); return { results: body.items.map((x) => ({ ok: true, code: "plain_text" })) }; };
const view = FX.views.genList(main);
await flush();
const paste = main.querySelector("textarea");
const add = findText(main, "button", "加入粘貼的文字");
const submit = findText(main, "button", "導入");
const status = main.querySelector('.gen-import [aria-live="polite"]');
paste.value = "\u001b[31m策略";
paste.dispatchEvent(new Event("input", { bubbles: true }));
assert.ok(!add.disabled, "non-whitespace control-character text can be queued for validation");
add.click();
assert.ok(text(main.querySelector(".gen-item")).includes("內容不是純文本（含控制字符）"), "control-character reason is visible on the item");
assert.ok(submit.disabled && text(status).includes("沒有有效內容"), "invalid item cannot enable import");
submit.click(); await flush();
assert.deepEqual(posts, [], "attempted invalid import emits no request");
paste.value = "\u000b";
paste.dispatchEvent(new Event("input", { bubbles: true }));
assert.ok(!add.disabled, "a trimmed control character can still be added for an explicit validation reason");
add.click();
assert.equal(main.querySelectorAll(".gen-item").length, 2);
assert.ok(text(main.querySelectorAll(".gen-item")[1]).includes("內容不是純文本（含控制字符）"));
assert.ok(submit.disabled, "invalid items remain blocked");
paste.value = "valid strategy\ntext\twith tab";
paste.dispatchEvent(new Event("input", { bubbles: true }));
add.click();
assert.ok(!submit.disabled, "valid plain text still enables import");
submit.click(); await flush();
assert.equal(posts.length, 1);
assert.equal(posts[0].path, "/api/gen/import");
assert.deepEqual(posts[0].body.items.map((x) => x.text), ["valid strategy\ntext\twith tab"]);
assert.equal(main.querySelectorAll(".gen-item").length, 2, "invalid items remain visible after valid import");
view.destroy();
''')


def test_empty_gen_cancel_sends_nothing_and_selected_queued_item_cancels():
    run_dom("common.js", "gen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const good = { settings: { provider: "codex", model: "model", effort: "low", timeout_minutes: 10,
  verify_timeout_minutes: 10, upload_max_kb: 512, upload_max_files: 5 }, queue: { paused: false, max_parallel: 1 },
  symbols: ["EURUSD"], tasks: [{ code: "queued_one", name: "Queued one", symbol: "EURUSD", state: "queued",
    state_label: "排隊中", updated: "2026-11-28T00:00:00Z" }] };
FX.get = async () => good;
const posts = [];
FX.post = async (path, body) => { posts.push({ path, body }); return {}; };
const confirmations = [];
window.confirm = (message) => { confirmations.push(message); return true; };
const view = FX.views.genList(main);
await flush();
const cancel = findText(main, "button", "取消所選");
assert.ok(cancel.disabled, "cancel is disabled without a selected task");
cancel.click(); await flush();
assert.deepEqual(posts, [], "empty cancellation emits no request");
main.querySelector('button[data-tab="working"]').click();
const row = main.querySelector("tbody tr");
const pick = row.querySelector('input[type="checkbox"]');
pick.checked = true;
pick.dispatchEvent(new Event("change", { bubbles: true }));
assert.ok(!cancel.disabled, "queued selection enables cancellation");
cancel.click(); await flush();
assert.equal(posts.length, 1);
assert.equal(posts[0].path, "/api/gen/cancel");
assert.deepEqual(posts[0].body.codes, ["queued_one"]);
assert.equal(confirmations.length, 1);
assert.ok(confirmations[0].includes("1 項") && confirmations[0].includes("queued_one"));
view.destroy();
''')


def test_ruling_requires_required_answer_and_reports_answer_count():
    run_dom("common.js", "gen.js", code=r'''
FX.setTitle = () => {};
FX.get = async (path) => {
  assert.equal(path, "/api/gen/alpha");
  return { code: "alpha", name: "Alpha", symbol: "EURUSD", state: "awaiting_ruling", state_label: "等待裁定",
    updated: "2026-11-28T00:00:00Z", actions: { rule: true }, steps: [], questions: [
      { id: "q1", text: "Required question", required: true, options: [{ key: "a", text: "Answer A" }] },
      { id: "q2", text: "Optional question", required: false, options: [{ key: "b", text: "Answer B" }] },
    ] };
};
const posts = [];
FX.post = async (path, body) => { posts.push({ path, body }); return {}; };
const view = FX.views.gen(main, "alpha");
await flush();
const submit = findText(main, "button", "提交裁定");
const status = main.querySelector('[role="status"]');
assert.ok(submit.disabled);
assert.ok(text(status).includes("將套用答案 0/2 題；必答 0/1 題"));
submit.click(); await flush();
assert.deepEqual(posts, [], "empty ruling sends no request");
const required = main.querySelector('input[type="radio"][value="a"]');
required.checked = true;
required.dispatchEvent(new Event("change", { bubbles: true }));
assert.ok(!submit.disabled, `${text(status)} checked=${required.checked} listeners=${required.listeners?.get("change")?.size}`);
assert.ok(text(status).includes("將套用答案 1/2 題；必答 1/1 題"));
submit.click(); await flush();
assert.equal(posts.length, 1);
assert.equal(posts[0].path, "/api/gen/alpha/ruling");
assert.deepEqual(Object.keys(posts[0].body.answers), ["q1"]);
view.destroy();
''')
