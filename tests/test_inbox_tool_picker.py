"""收件庫「設定批量轉換」的生成工具選擇：用 node 跑真實的前端檔案（假 DOM、假 fetch，不碰真數據）。"""
import json
import pathlib
import shutil
import subprocess

import pytest

STATIC = pathlib.Path(__file__).parents[1] / "src" / "fx" / "web" / "static"
NODE = shutil.which("node")

FAKE_DOM = r"""
class Node_ { constructor() { this.childNodes = []; this.parentNode = null; }
  appendChild(c) { if (c.parentNode) c.parentNode.removeChild(c); this.childNodes.push(c); c.parentNode = this; return c; }
  append(...cs) { for (const c of cs) this.appendChild(typeof c === "string" ? new Text_(c) : c); }
  replaceChildren(...cs) { this.childNodes = []; this.append(...cs); }
  get firstChild() { return this.childNodes[0] || null; }
  get parentElement() { return this.parentNode; }
  removeChild(c) { this.childNodes = this.childNodes.filter((x) => x !== c); c.parentNode = null; return c; } }
class Text_ extends Node_ { constructor(t) { super(); this.nodeType = 3; this.data = t; } get textContent() { return this.data; } }
class El_ extends Node_ { constructor(tag) { super(); this.nodeType = 1; this.tagName = tag; this.attrs = {}; this.style = {}; this.handlers = {};
  this.classList = { add() {}, toggle() {}, contains: () => false }; this._value = ""; this.hidden = false; this.disabled = false; }
  setAttribute(k, v) { this.attrs[k] = v; } getAttribute(k) { return this.attrs[k]; }
  addEventListener(t, f) { (this.handlers[t] = this.handlers[t] || []).push(f); }
  async fire(t) { for (const f of this.handlers[t] || []) await f({ preventDefault() {} }); }
  focus() {} showModal() {} close() {}
  querySelector() { return null; } querySelectorAll() { return []; }
  get options() { return this.childNodes.filter((c) => c.tagName === "option"); }
  get value() { return this._value; }
  set value(v) { this._value = String(v); }
  set textContent(t) { this.childNodes = [new Text_(String(t))]; }
  get textContent() { return this.childNodes.map((c) => c.textContent).join(""); } }
globalThis.Node = Node_;
globalThis.document = { createElement: (t) => new El_(t), createTextNode: (t) => new Text_(t), createElementNS: (n, t) => new El_(t),
  addEventListener() {}, documentElement: new El_("html"), querySelector: () => null, querySelectorAll: () => [], getElementById: () => null };
globalThis.window = globalThis; globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.location = { hash: "" }; globalThis.addEventListener = () => {};
globalThis.navigator = {};
const calls = [];
let gen = null, genFails = false;
globalThis.fetch = async (path, opts) => {
  const method = (opts && opts.method) || "GET";
  const body = opts && opts.body ? JSON.parse(opts.body) : null;
  calls.push({ method, path, body });
  const reply = (obj, status = 200) => ({ ok: status < 400, status, json: async () => obj });
  if (path === "/api/gen" && method === "GET") return genFails ? reply({ error: "壞了" }, 500) : reply({ settings: gen });
  if (path === "/api/gen/provider") { gen = { ...gen, provider: body.provider }; return reply({ ok: true }); }
  if (path === "/api/gen/agents") { gen = { ...gen, agent_roles: body.roles }; return reply({ ok: true }); }
  if (path === "/api/inbox") return reply({ counts: {}, ideas: [
    {key: "new", name: "測試", score: 80, generation_eligible: true, sampling_eligible: true}
  ], marks: {}, screen_list: [], max_parallel: 3, scanned_at: null });
  if (path === "/api/inbox/plan") return reply({ plan: null, last: null });
  return reply({ error: "未預期的請求 " + path }, 404);
};
const walk = (n, f) => { f(n); for (const c of n.childNodes || []) walk(c, f); };
const find = (n, pred) => { let r = null; walk(n, (x) => { if (!r && pred(x)) r = x; }); return r; };
const textOf = (n) => n.textContent;
const tick = () => new Promise((r) => setTimeout(r, 0));
"""


def run(body: str, tmp_path) -> dict:
    files = "\n".join((STATIC / "js" / f).read_text(encoding="utf-8") for f in ("common.js", "inbox.js"))
    script = FAKE_DOM + files + "\n(async () => {\n" + body + "\n})().then(() => process.exit(0), (e) => { console.error(e); process.exit(1); });\n"
    p = tmp_path / "t.js"
    p.write_text(script, encoding="utf-8")
    r = subprocess.run([NODE, str(p)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


SETUP = r"""
gen = { provider: "codex", providers: { claude: "Claude Code CLI", codex: "Codex CLI" },
  agents: { a1: { name: "GPT-6.1 Sol", provider: "codex", model: "gpt-6.1", available: true },
            a2: { name: "Opus", provider: "claude", model: "opus", available: true },
            a3: { name: "Gone", provider: "claude", model: "x", available: false } },
  agent_roles: { sheet: "a1", impl: null, review: null } };
const main = document.createElement("div");
FX.views.inbox(main);
await tick(); await tick();
const pick = find(main, (x) => x.attrs?.["aria-label"] === "選取 測試");
pick.checked = true; await pick.fire("change");
const configure = find(main, (x) => x.tagName === "button" && textOf(x) === "設定批量轉換");
await configure.handlers.click[0]();
const form = find(main, (x) => x.tagName === "form");
const selects = [];
walk(form, (x) => { if (x.tagName === "select" && /生成工具|用的工具/.test(x.attrs["aria-label"])) selects.push(x); });
"""


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_picker_prefilled_and_summary(tmp_path):
    out = run(SETUP + r"""
await tick();
const labels = {}; selects.forEach((x) => { labels[x.attrs["aria-label"]] = x.value; });
const sheet = selects.find((s) => s.attrs["aria-label"] === "寫規則單用的工具");
console.log(JSON.stringify({ labels, line: textOf(find(main, (x) => x.tagName === "span" && textOf(x).startsWith("生成工具："))),
  options: sheet.options.map((o) => textOf(o)), hint: textOf(form).includes("與策略生成頁共用；更改後，之後開始的步驟都用新的選擇，進行中的步驟不受影響。") }));
""", tmp_path)
    assert out["labels"] == {"生成工具": "codex", "寫規則單用的工具": "a1", "寫實現用的工具": "", "抽查用的工具": ""}
    assert out["line"] == "生成工具：寫規則單 GPT-6.1 Sol／寫實現 沿用 Codex CLI／抽查 沿用 Codex CLI"
    assert out["options"] == ["使用全域工具", "GPT-6.1 Sol（codex · gpt-6.1）", "Opus（claude · opus）"]  # 不可用的不列出
    assert out["hint"] is True


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_picker_posts_provider_and_roles(tmp_path):
    out = run(SETUP + r"""
await tick();
const provider = selects.find((s) => s.attrs["aria-label"] === "生成工具");
provider.value = "claude"; await provider.fire("change");
const impl = selects.find((s) => s.attrs["aria-label"] === "寫實現用的工具");
impl.value = "a2"; await impl.fire("change");
await tick();
console.log(JSON.stringify({ posts: calls.filter((c) => c.method === "POST"), disabled: selects.map((s) => s.disabled),
  line: textOf(find(main, (x) => x.tagName === "span" && textOf(x).startsWith("生成工具："))) }));
""", tmp_path)
    assert out["posts"] == [
        {"method": "POST", "path": "/api/gen/provider", "body": {"provider": "claude"}},
        {"method": "POST", "path": "/api/gen/agents", "body": {"roles": {"sheet": "a1", "impl": "a2", "review": None}}},
    ]
    assert out["disabled"] == [False] * 4
    assert out["line"] == "生成工具：寫規則單 GPT-6.1 Sol／寫實現 Opus／抽查 沿用 Claude Code CLI"


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_picker_load_failure_does_not_block_submit(tmp_path):
    out = run(r"""
genFails = true;
const main = document.createElement("div");
FX.views.inbox(main);
await tick(); await tick();
const pick = find(main, (x) => x.attrs?.["aria-label"] === "選取 測試");
pick.checked = true; await pick.fire("change");
const configure = find(main, (x) => x.tagName === "button" && textOf(x) === "設定批量轉換");
await configure.handlers.click[0]();
await tick();
const form = find(main, (x) => x.tagName === "form");
const submit = find(form, (x) => x.tagName === "button" && textOf(x) === "開始轉換");
console.log(JSON.stringify({ text: textOf(form), submitDisabled: submit.disabled }));
""", tmp_path)
    assert "讀不到生成工具設定" in out["text"] and out["submitDisabled"] is False


def test_gen_page_uses_shared_helper():
    src = (STATIC / "js" / "gen.js").read_text(encoding="utf-8")
    assert "FX.genTool.agentOptions" in src


# ── 轉換狀態：徽章、篩選、全選 ─────────────────────────────
def _idea(key, code=None, outcome=None, label="", mark=None, name=None):
    row = {"key": key, "title": name or key, "name": name or key, "type": "main", "symbol": "EURUSD", "instrument": "EURUSD",
           "score": 50, "tags": [], "complete": True, "n_questions": 0, "elements": [], "mark": mark, "code": code,
           "changed": False}
    if outcome:
        row["conversion"] = {"state": "x", "label": label, "outcome": outcome}
    return row


CONV_SETUP = r"""
const ideas = [
  IDEA("a-new"), IDEA("b-fail", "c_fail", "failed", "抽查沒有結論"), IDEA("c-run", "c_run", "running", "寫實現中"),
  IDEA("d-done", "c_done", "done", "已凍結"), IDEA("e-gone", "c_gone", "missing", "生成任務已不存在", "todo"),
  IDEA("f-wait", "c_wait", "waiting", "中斷待核實"),
];
const store = {};
globalThis.localStorage = { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } };
const realFetch = globalThis.fetch;
globalThis.fetch = async (path, opts) => path === "/api/inbox"
  ? { ok: true, status: 200, json: async () => ({ counts: {}, ideas, marks: { todo: "要做" }, screen_list: [], max_parallel: 3, scanned_at: "2026-01-01T00:00:00Z" }) }
  : realFetch(path, opts);
const main = document.createElement("div");
FX.views.inbox(main);
await tick(); await tick();
const sel = find(main, (x) => x.tagName === "select" && x.attrs["aria-label"] === "篩選轉換狀態");
"""


def _conv(body, tmp_path):
    return run(CONV_SETUP.replace("IDEA", "mk") .replace("const ideas", _MK + "\nconst ideas") + body, tmp_path)


_MK = r"""const mk = (key, code = null, outcome = null, label = "", mark = null) => {
  const row = { key, title: key, name: key, type: "main", symbol: "EURUSD", instrument: "EURUSD", score: 50, tags: [], complete: true,
    n_questions: 0, elements: [], mark, code, changed: false, generation_eligible: true, sampling_eligible: !code };
  if (outcome) row.conversion = { state: "x", label, outcome };
  return row; };"""


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_conversion_default_filter_counts_and_badges(tmp_path):
    out = _conv(r"""
const text = () => textOf(main);
const rows = () => { const r = []; walk(main, (x) => { if (x.tagName === "tr" && x.parentNode && x.parentNode.tagName === "tbody") r.push(textOf(x)); }); return r; };
const result = { value: sel.value, options: sel.options.map((o) => textOf(o)), def: rows() };
const pick = async (v) => { sel.value = v; await sel.fire("change"); return rows(); };
result.done = await pick("done"); result.running = await pick("running"); result.failed = await pick("failed");
result.waiting = await pick("waiting");
result.none = await pick("none"); result.all = await pick("all");
result.incomplete = await pick("incomplete"); result.attention = await pick("attention");
console.log(JSON.stringify(result));
""", tmp_path)
    assert out["value"] == "ready"
    assert out["options"] == ["可轉換（1）", "原稿待核實（0）", "需處理（2）", "等待資料（0）", "未完成轉換（4）", "未轉換（2）",
                              "轉換失敗（1）", "待人工核實（1）", "轉換中（1）", "已轉換成功（1）",
                              "已取消或跳過（0）", "已淘汰（0）", "全部（6）"]
    assert len(out["def"]) == 1 and "a-new" in out["def"][0]
    assert len(out["incomplete"]) == 4 and not any("d-done" in r or "c-run" in r for r in out["incomplete"])
    assert out["attention"] == out["failed"] + out["waiting"]
    assert len(out["waiting"]) == 1 and "中斷待核實" in out["waiting"][0]
    assert any("轉換失敗：抽查沒有結論" in r for r in out["failed"])
    assert any("轉換中：寫實現中" in r for r in out["running"])
    assert any("已凍結（在策略庫）" in r for r in out["done"])
    assert [("生成任務已不存在" in r) for r in out["none"]].count(True) == 1 and len(out["none"]) == 2
    assert len(out["all"]) == 6


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_conversion_filter_opens_ready_even_when_previous_choice_was_done(tmp_path):
    out = run(_MK + r"""
globalThis.localStorage = { getItem: () => "done", setItem() {} };
const main = document.createElement("div"); FX.views.inbox(main); await tick();
console.log(JSON.stringify({ v: find(main, (x) => x.tagName === "select" && x.attrs["aria-label"] === "篩選轉換狀態").value }));
""", tmp_path)
    assert out["v"] == "ready"


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_select_all_skips_done_and_running_but_allows_failed_for_marking(tmp_path):
    out = _conv(r"""
sel.value = "all"; await sel.fire("change");
const boxes = []; walk(main, (x) => { if (x.tagName === "input" && x.attrs.type === "checkbox") boxes.push(x); });
const head = boxes[0];
head.checked = true; await head.fire("change");
const text = textOf(main);
const rowBoxes = []; walk(main, (x) => { if (x.tagName === "input" && x.attrs.type === "checkbox") rowBoxes.push(x); });
console.log(JSON.stringify({ selected: /已選 3 個/.test(text), disabled: rowBoxes.slice(1).map((b) => [b.disabled, b.attrs.title || ""]) }));
""", tmp_path)
    assert out["selected"] is True
    assert out["disabled"] == [[False, ""], [False, "轉換失敗：可批量標記，但不能批量轉換（請到策略生成頁重跑）"], [True, "正在轉換中"],
                               [True, "已凍結在策略庫，不需要再轉換"], [False, ""], [True, "請到生成流程核對已有產物後再繼續"]]


def test_inbox_conversion_mapping(tmp_path):
    import types

    from fx.genflow import state as gstate
    from fx.inbox.service import Inbox

    root = tmp_path / "strategies"
    for code, st in {"ok": {"state": "frozen"}, "bad": {"state": "review_failed"}, "mis": {"state": "review_mismatch"},
                     "imp": {"state": "impl_failed"}, "skip": {"state": "skipped"}, "run": {"state": "running", "running_step": "impl"},
                     "rul": {"state": "awaiting_ruling"}, "que": {"state": "queued"},
                     "frz": {"state": "freezable"}}.items():
        (root / code).mkdir(parents=True)
        (root / code / gstate.STATE_NAME).write_text(__import__("json").dumps(st), encoding="utf-8")
    inbox = Inbox.__new__(Inbox)
    inbox.flow = types.SimpleNamespace(root=root)
    rows = [{"code": c} for c in ("ok", "bad", "mis", "imp", "skip", "run", "rul", "que", "frz", "gone", None)]
    inbox._conversions(rows)
    got = {r["code"]: r.get("conversion", {}).get("outcome") for r in rows}
    assert got == {"ok": "done", "bad": "failed", "mis": "failed", "imp": "failed", "skip": "failed", "run": "running",
                   "rul": "running", "que": "running", "frz": "failed", "gone": "missing", None: None}
    assert rows[5]["conversion"]["label"] == "寫實現中" and "conversion" not in rows[-1]
    inbox.flow = types.SimpleNamespace()  # 沒有流程 → 不附 conversion
    rows = [{"code": "ok"}]
    inbox._conversions(rows)
    assert "conversion" not in rows[0]
