"""Regression coverage for accessible strategy and run table navigation."""
from pathlib import Path


STATIC = Path(__file__).parents[1] / "src/fx/web/static/js"


def test_run_strategy_name_is_a_full_keyboard_link():
    source = (STATIC / "list.js").read_text(encoding="utf-8")
    assert '{ key: "strategy_title", label: "策略"' in source
    assert 'h("a.strategy-table-link", { href: "#/run/" + encodeURIComponent(r.run_id)' in source
    assert '"aria-label": `打開回測：${name}`' in source
    assert 'title: name' in source
    assert 'onclick: (e) => e.stopPropagation()' in source
    assert 'onRow: (r) => FX.go("#/run/" + encodeURIComponent(r.run_id))' in source


def test_screen_strategy_name_keeps_full_name_and_code_link():
    from m6_dom import run_dom

    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {}; FX.mountProjection = () => () => {};
const visits = [];
FX.go = (href) => visits.push(href);
const name = "完整策略名稱與週期說明".repeat(6);
const rows = ["normal", "legacy"].map(code => ({code, name,
  freeze: {version: 1, status: "frozen"}, record_state: "none", gate_results: {}, gate_statuses: []}));
FX.get = async (path) => {
  if (path === "/api/screen") return {strategies: rows};
  if (path === "/api/screen/jobs") return {jobs: [], workers: [], summary: {},
    strategies: rows.map(({code}) => ({code, version: 1, eligible: code === "normal", legacy_screen: code === "legacy"}))};
  if (path === "/api/screen/cache") return {jobs: [], symbols: []};
  if (path === "/api/screen/_lifecycle") return {total: 0, omitted: 0, stages: []};
  throw new Error(path);
};
const view = FX.views.screenList(main);
await flush();
for (const [code, href] of [["normal", "#/screen/normal"], ["legacy", "#/screen/legacy?view=legacy"]]) {
  const link = main.querySelector('a[data-focus-key="screen-name-' + code + '"]');
  assert.equal(text(link), name);
  assert.equal(link.getAttribute("title"), name);
  assert.equal(link.getAttribute("href"), href);
  assert.ok(link.getAttribute("aria-label").includes(code));
  link.focus();
  assert.equal(document.activeElement, link);
  link.closest("tr").click();
  assert.equal(visits.pop(), href);
}
view.destroy();
''')


def test_strategy_library_has_keyboard_detail_link():
    source = (STATIC / "strategies.js").read_text(encoding="utf-8")
    assert 'h("a.mono.strategy-table-link", { href: "#/strategies/" + encodeURIComponent(v)' in source
    assert '"aria-label": `打開策略 ${v}' in source


def test_generation_table_sort_controls_are_native_and_announce_direction():
    source = (STATIC / "gen.js").read_text(encoding="utf-8")
    assert 'h("th", { scope: "col"' in source
    assert 'h("button.grid-sort", { type: "button"' in source
    assert 'x.th.setAttribute("aria-sort", asc ? "ascending" : "descending")' in source
    assert 'else x.th.removeAttribute("aria-sort")' in source
    assert 'x.th.className =' in source
