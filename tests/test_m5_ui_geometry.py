"""UI interaction and geometry checks with a portable Node fallback."""
from __future__ import annotations

import re
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
APP_CSS = ROOT / "src/fx/web/static/app.css"
RISK_CSS = ROOT / "src/fx/web/static/risk.css"
COMMON_JS = ROOT / "src/fx/web/static/js/common.js"
NODE = shutil.which("node")


def _rules(css: str) -> list[tuple[str, str]]:
    """Read simple rules, including rules nested in media blocks."""
    return [(m.group(1).strip(), m.group(2)) for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css)]


def _min_size(rules: list[tuple[str, str]], selector_fragment: str) -> tuple[float, float]:
    width = height = 0.0
    for selectors, body in rules:
        if selector_fragment not in selectors:
            continue
        declarations = dict(re.findall(r"([\w-]+)\s*:\s*([^;]+)", body))
        for prop in ("min-width", "min-inline-size", "width", "inline-size"):
            m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)px\s*", declarations.get(prop, ""))
            if m:
                width = max(width, float(m.group(1)))
        for prop in ("min-height", "min-block-size", "height", "block-size"):
            m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)px\s*", declarations.get(prop, ""))
            if m:
                height = max(height, float(m.group(1)))
    return width, height


def test_keyboard_targets_have_44px_minimum():
    app_rules = _rules(APP_CSS.read_text(encoding="utf-8"))
    risk_rules = _rules(RISK_CSS.read_text(encoding="utf-8"))
    targets = [
        (app_rules, ".operation-actions .btn"),
        (app_rules, ".overview-page .plate a"),
        (app_rules, ".overview-page .feed a"),
        (app_rules, ".projection-count summary"),
        (app_rules, ".projection-id, .projection-pipeline-head a"),
        (app_rules, ".shadow-page :is(.btn, select, summary)"),
        (risk_rules, ".risk-page :is(summary, .btn)"),
        (app_rules, ".core-link"),
        (app_rules, ".grid-sort"),
    ]
    for rules, selector in targets:
        width, height = _min_size(rules, selector)
        assert width >= 44, f"{selector} has no 44px minimum width: {width}"
        assert height >= 44, f"{selector} has no 44px minimum height: {height}"

@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_sortable_table_controls_are_buttons_and_restore_keyboard_focus(tmp_path: Path):
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
class El {
  constructor(tag) { this.tagName = tag; this.children = []; this.attrs = {}; this.handlers = {};
    this.className = ''; this.style = {}; this.classList = { add: (...xs) => { this.className += ' ' + xs.join(' '); } }; }
  appendChild(x) { this.children.push(x); x.parentNode = this; return x; }
  append(...xs) { xs.forEach(x => this.appendChild(x)); }
  removeChild(x) { this.children = this.children.filter(y => y !== x); return x; }
  get firstChild() { return this.children[0] || null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(k, fn) { this.handlers[k] = fn; }
  focus() { document.activeElement = this; }
  closest() { return null; }
  get textContent() { return (this._textContent || '') + this.children.map(c => c.textContent || '').join(''); }
  set textContent(v) { this._textContent = String(v); this.children = []; }
}
globalThis.Node = El;
globalThis.window = globalThis;
globalThis.document = { activeElement: null, documentElement: new El('html'), body: new El('body'),
  createElement: tag => new El(tag), createTextNode: text => Object.assign(new El('#text'), { textContent: String(text) }),
  createElementNS: (_ns, tag) => new El(tag), addEventListener() {}, removeEventListener() {}, dispatchEvent() {},
  getElementById() { return null; }, querySelector() { return null; } };
globalThis.location = { hash: '#/' };
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' });
globalThis.CustomEvent = class { constructor(type) { this.type = type; } };
globalThis.require = require;
vm.runInThisContext(fs.readFileSync(process.argv[2], 'utf8'));
const table = FX.sortableTable([{ key: 'name', label: '策略' }, { key: 'score', label: '分數', num: true }],
  [{ name: 'alpha', score: 2 }, { name: 'beta', score: 1 }], { sortKey: 'name' });
const find = (node, pred) => { if (pred(node)) return node; for (const child of node.children || []) { const got = find(child, pred); if (got) return got; } return null; };
const sort = find(table, e => e.tagName === 'button' && e.className.includes('grid-sort'));
assert.ok(sort, 'sortable headers render a native button');
assert.equal(sort.attrs.type, 'button');
assert.equal(sort.attrs['aria-sort'], undefined); // state belongs to the th
const th = sort.parentNode;
assert.equal(th.attrs['aria-sort'], 'ascending');
sort.handlers.click();
assert.equal(document.activeElement.tagName, 'button');
assert.ok(document.activeElement.className.includes('grid-sort'));
const newTh = document.activeElement.parentNode;
assert.equal(newTh.attrs['aria-sort'], 'descending');
assert.equal(FX.pageLabel('shadow'), '影子作業狀態');
assert.equal(FX.joinText([null, '', false, [], 'alpha', undefined]), 'alpha');
const unknown = FX.stateBadge('future_state');
assert.equal(unknown.textContent, '未知');
assert.equal(unknown.attrs.title, 'future_state');
const projection = FX.projectionPanel('影子作業狀態', {
  cards: [{ id: 'shadow', state: 'future_state' }],
  counts: { running: { count: 1, ids: ['pipe-1'] } },
  pipelines: [{ id: 'pipe-1', strategy: 'alpha', symbol: 'EURUSD', timeframe: 'M5', state: 'running' }],
}, '#/shadow');
const links = [];
const walk = node => { if (node.tagName === 'a') links.push(node); for (const child of node.children || []) walk(child); };
walk(projection);
assert.ok(links.some(a => a.className.includes('projection-id') && a.attrs.href === '#/shadow/pipe-1'));
assert.ok(links.some(a => a.attrs.href === '#/shadow/pipe-1' && a.parentNode.className.includes('projection-pipeline-head')));
assert.equal(projection.textContent.includes('future_state'), false);
"""
    script_path = tmp_path / "sortable_focus.js"
    script_path.write_text(script, encoding="utf-8")
    result = subprocess.run([NODE, str(script_path), str(COMMON_JS)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_focus_visible_contract_is_defined_for_all_themes():
    source = APP_CSS.read_text(encoding="utf-8")
    assert re.search(r":focus-visible\s*\{[^}]*outline\s*:\s*2px\s+solid\s+var\(--accent\)", source)
    assert "html[data-theme=\"light\"]" in source


def build_offline_chrome_fixture(path: Path) -> Path:
    """Build six self-contained local Chrome frames; no network or server."""
    app_css = APP_CSS.read_text(encoding="utf-8")
    risk_css = RISK_CSS.read_text(encoding="utf-8")
    markup = '''<main class="fixture-grid">
 <section class="panel operations-page"><h3>系統作業</h3><div class="operation-actions fixture-controls"><button class="btn" data-audit-control>查看狀態</button><button class="btn" data-audit-control>重新整理</button></div></section>
 <section class="panel overview-page"><h3>總覽</h3><div class="plate">最近作業 <a href="#fixture" data-audit-control>查看詳情</a></div><ul class="feed"><li><a class="t" href="#fixture" data-audit-control>策略完整名稱與最近狀態</a></li></ul></section>
 <section class="panel"><h3>共用狀態投影</h3><div class="projection-counts"><details class="projection-count" open><summary data-audit-control><b>執行中 1</b></summary><span class="projection-id-list"><a class="projection-id" href="#fixture" data-audit-control>pipeline-alpha</a></span></details></div>
  <article class="projection-pipeline"><div class="projection-pipeline-head"><a class="mono" href="#fixture" data-audit-control>pipeline-alpha</a><span>EURUSD M5</span><span class="badge">執行中</span></div></article></section>
 <section class="panel shadow-page"><h3>影子運行</h3><div class="fixture-controls"><a class="shadow-pipeline-link" href="#fixture" data-audit-control>pipeline-alpha</a><span class="badge">自動</span></div></section>
 <section class="panel risk-page"><h3>帳戶風控</h3><div class="risk-pagination"><button class="btn" data-audit-control>上一頁</button><span class="risk-pagination-label">第 1／2 頁</span><button class="btn" data-audit-control>下一頁</button></div>
  <details class="risk-decision" open><summary data-audit-control><span class="risk-decision-title">風控判定 · EURUSD</span><span class="badge">已記錄</span><span class="small">2026-11-27</span></summary></details></section>
 <section class="panel"><h3>系統核心</h3><div class="fixture-controls"><button class="core-link" type="button" aria-label="系統音效" aria-pressed="true" data-audit-control>開</button></div></section>
 <section class="panel"><h3>可排序表格</h3><div class="table-wrap"><table class="grid"><thead><tr><th aria-sort="ascending"><button class="grid-sort" type="button" data-audit-control>策略名稱</button></th></tr></thead><tbody><tr><td>alpha</td></tr></tbody></table></div></section>
</main>'''
    inner = f'''<!doctype html><html data-theme="THEME"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>{app_css}\n{risk_css}
body {{ padding:16px; }} .fixture-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr)); gap:16px; }} .fixture-controls {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; }}
</style></head><body>{markup}</body></html>'''
    inner = json.dumps(inner, ensure_ascii=False)
    html = f'''<!doctype html><html><head><meta charset="utf-8"><title>M5 UI geometry matrix (offline)</title>
<style>body{{font:14px system-ui;padding:16px;background:#111;color:#ddd}}iframe{{display:block;border:1px solid #789;margin:12px 0 24px}}pre{{white-space:pre-wrap;padding:12px;background:#20242c}}</style></head>
<body><h1>M5 UI geometry / keyboard focus · offline fixture</h1><p>Uses embedded app.css and risk.css with representative view markup. No requests, services, or external resources.</p><pre id="report">Running six width/theme measurements…</pre><div id="frames"></div>
<script>
const template = {inner};
const sizes = [1440, 1280, 900], themes = ['dark', 'light'];
const selectors = '[data-audit-control]';
function frameHtml(width, theme) {{ return template.replace('THEME', theme); }}
function measure(frame, width, theme) {{
 const win=frame.contentWindow, doc=frame.contentDocument, nodes=[...doc.querySelectorAll(selectors)], failures=[], rows=[], boxes=[];
 const originalY=win.scrollY;
 if (win.innerWidth !== width) failures.push(`viewport width mismatch: requested ${{width}}, measured ${{win.innerWidth}}`);
 for (const el of nodes) {{
  el.scrollIntoView({{block:'center',inline:'center'}}); el.focus({{preventScroll:true}});
  const r=el.getBoundingClientRect(), css=win.getComputedStyle(el), focus=el.matches(':focus-visible') && css.outlineStyle!=='none' && parseFloat(css.outlineWidth)>=2;
  const hit=doc.elementFromPoint(r.left+r.width/2,r.top+r.height/2), hitOk=hit===el || el.contains(hit);
  const item={{x:r.left+win.scrollX,y:r.top+win.scrollY,w:r.width,h:r.height}}; boxes.push(item);
  if (r.width<44 || r.height<44) failures.push(`small ${{el.tagName.toLowerCase()}} ${{r.width.toFixed(1)}}×${{r.height.toFixed(1)}}: ${{el.textContent.trim()}}`);
  if (!focus) failures.push(`focus outline missing: ${{el.textContent.trim()}}`);
  if (!hitOk) failures.push(`center hit misses: ${{el.textContent.trim()}}`);
  rows.push(`${{el.tagName.toLowerCase()}} ${{r.width.toFixed(1)}}×${{r.height.toFixed(1)}} · focus ${{focus?'ok':'missing'}} · hit ${{hitOk?'ok':'miss'}} · ${{el.textContent.trim()}}`);
 }}
 for (let i=0;i<boxes.length;i++) for(let j=i+1;j<boxes.length;j++) {{ const a=boxes[i],b=boxes[j];
  if(a.x<b.x+b.w && a.x+a.w>b.x && a.y<b.y+b.h && a.y+a.h>b.y) failures.push(`overlap: ${{nodes[i].textContent.trim()}} / ${{nodes[j].textContent.trim()}}`);
 }}
 win.scrollTo(0,originalY);
 const status=failures.length?`FAIL · ${{failures.length}} issue(s)\\n${{failures.join('\\n')}}`:'PASS · no small targets, focus gaps, hit misses, or overlaps';
 return `WIDTH ${{width}} · THEME ${{theme}} · ${{nodes.length}} controls\\n${{status}}\\n${{rows.join('\\n')}}`;
}}
async function runMatrix() {{
 const host=document.getElementById('frames'), results=[];
 for(const theme of themes) for(const width of sizes) {{
  const frame=document.createElement('iframe'); frame.width=String(width); frame.style.width=width+'px'; frame.style.height='900px';
  host.appendChild(frame);
  await new Promise(resolve=>{{frame.onload=resolve; frame.srcdoc=frameHtml(width,theme);}});
  results.push(measure(frame,width,theme));
 }}
 document.getElementById('report').textContent=results.join('\\n\\n');
}}
runMatrix();
</script></body></html>'''
    path.write_text(html, encoding="utf-8")
    return path


def test_build_offline_native_chrome_fixture(tmp_path: Path):
    fixture = build_offline_chrome_fixture(tmp_path / "m5_ui_geometry.html")
    html = fixture.read_text(encoding="utf-8")
    assert "runMatrix()" in html
    assert "WIDTH" in html and "THEME" in html
    assert "data-audit-control" in html
    assert "fetch(" not in html and "XMLHttpRequest" not in html


def test_optional_playwright_matrix_and_keyboard(tmp_path: Path):
    playwright_api = pytest.importorskip("playwright.sync_api")
    fixture = build_offline_chrome_fixture(tmp_path / "m5_ui_geometry.html")
    executable = os.environ.get("M5_CHROMIUM_EXECUTABLE")
    if not executable:
        candidates = sorted(Path.home().glob("Library/Caches/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"))
        executable = str(candidates[-1]) if candidates else None
    playwright = playwright_api.sync_playwright().start()
    try:
        try:
            browser = playwright.chromium.launch(headless=True, executable_path=executable)
        except Exception as exc:
            pytest.skip(f"Chromium 無法在此環境啟動：{exc}")
        try:
            page = browser.new_page(viewport={"width": 1600, "height": 1000})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route("**/*", lambda route: route.abort() if route.request.url.startswith(("http:", "https:", "ws:", "wss:")) else route.continue_())
            page.goto(fixture.as_uri(), wait_until="load")
            page.wait_for_function("document.querySelector('#report')?.textContent.includes('WIDTH 900 · THEME light')")
            report = page.locator("#report").inner_text()
            assert "FAIL" not in report, report
            assert all(f"WIDTH {width} · THEME {theme}" in report for width in (1440, 1280, 900) for theme in ("dark", "light"))

            for frame in page.frames[1:]:
                controls = frame.locator("[data-audit-control]")
                count = controls.count()
                assert count >= 10
                controls.nth(0).focus()
                for index in range(1, count):
                    page.keyboard.press("Tab")
                    assert controls.nth(index).evaluate("el => el === document.activeElement"), f"Tab missed control {index}"
                controls.nth(count - 1).focus()
                for index in range(count - 2, -1, -1):
                    page.keyboard.press("Shift+Tab")
                    assert controls.nth(index).evaluate("el => el === document.activeElement"), f"Shift+Tab missed control {index}"
            assert not errors
        finally:
            browser.close()
    finally:
        playwright.stop()
