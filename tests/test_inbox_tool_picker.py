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
  if (path === "/api/inbox") return reply({ counts: {}, ideas: [], marks: {}, screen_list: [], max_parallel: 3, scanned_at: null });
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
