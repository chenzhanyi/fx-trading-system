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
    source = (STATIC / "screen.js").read_text(encoding="utf-8")
    assert 'h("span", { title: v || r.code }, v || "—")' in source
    assert 'h("a.strategy-table-link", { href: strategyLink(v), title: r.name || v' in source
    assert 'onRow: (r) => FX.go(strategyLink(r.code))' in source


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
