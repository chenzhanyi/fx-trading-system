"""策略詳情的回測摘要、實測切片與鍵盤操作。測試只載入靜態元件。"""
import json
from pathlib import Path

import pytest

from m6_dom import run_dom
from test_genflow_service_ui import chromium  # noqa: F401


STATIC = Path(__file__).resolve().parents[1] / "src/fx/web/static"
PERIOD = {"symbol": "EURUSD", "timeframe": "H1", "start": "2017-03-01T12:30:00Z", "end": "2020-01-01"}
PIPS = {"key": "expectancy_pips", "label": "每筆期望", "unit": "pips"}
USD = {"key": "net_pnl_usd", "label": "淨損益", "unit": "USD"}


def detail():
    charts = [
        {**PERIOD, "label": "正式高原 · 批次一", "formal": True, "status": "selected", "metric": PIPS,
         "axes": [{"key": "span", "label": "觀察期", "values": [1, 2, 3]},
                  {"key": "use_limit", "label": "限價開關", "values": [False, True]}],
         "fixed": {"swing_window": 15},
         "points": [
             {"coords": [1, False], "value": 1.25, "n_trades": 140, "baseline": True, "selected": True,
              "run_id": "sample-run"},
             {"coords": [3, False], "value": 0, "n_trades": 11, "run_id": None},
             {"coords": [2, True], "value": -0.0003, "n_trades": 110, "run_id": None},
         ]},
        {**PERIOD, "label": "探索回測 · 批次二", "formal": False, "status": None, "metric": USD,
         "axes": [{"key": "large_parameter_name_used_to_check_layout", "label": "突破以後成交的最短觀察期",
                   "values": list(range(1, 13))}],
         "fixed": {}, "points": [{"coords": [i], "value": i * 10, "n_trades": i, "selected": True}
                                 for i in range(1, 13)]},
    ]
    return {"code": "strategy", "version": 2, "freeze": {"status": "frozen", "version": 2},
            "has_code": True, "n_runs": 8,
            "results": {"version": 2, "summary": {**PERIOD, "source": "單次回測", "run_id": "run-1",
                        "metrics": [{**USD, "value": -102.5},
                                    {"key": "win_rate", "label": "勝率", "unit": "%", "value": 55.5},
                                    {"key": "n_trades", "label": "成交筆數", "unit": "筆", "value": 140}]},
                        "charts": charts}}


def test_empty_or_inconsistent_versions_keep_historical_results_out_of_the_summary():
    run_dom("common.js", "strategy_results.js", code="const current = " + json.dumps(detail()) + ";\n" + r"""
const missing = FX.strategyResults({...current, n_runs: 0, last_run: {run_id:"very-old"},
  results: {version: 2, summary: null, charts: [], summary_note: "尚無可核對的本版回測。"}});
assert.ok(text(missing).includes("待確認"));
assert.ok(text(missing).includes("跑一次回測"));
assert.equal(missing.querySelector("a"), null);
assert.equal(missing.querySelector("figure"), null);
assert.equal(missing.querySelector("dl"), null);
for (const d of [{...current, version: 3}, {...current, unstable: true},
                 {...current, results: {...current.results, version: null}}]) {
  const pane = FX.strategyResults(d);
  assert.ok(text(pane).includes("待核對"));
  assert.equal(pane.querySelector("button"), null);
  assert.ok(!text(pane).includes("102.50"));
  assert.equal(pane.querySelector("a").getAttribute("href"), "#/runs?strategy=strategy");
}
const archived = {...current.results.summary, source: "正式首輪回測（開發段）", run_id: null};
const checked = FX.strategyResults({...current, screen:{state:"current"},
  results:{...current.results, charts:[], summary:archived, chart_note:"本版只有固定參數。"}});
assert.equal(checked.querySelector("a").getAttribute("href"), "#/screen/strategy");
assert.ok(text(checked).includes("本版只有固定參數。"));
""")


def test_sparse_samples_do_not_fill_holes_or_merge_ambiguous_coordinates():
    run_dom("common.js", "strategy_results.js", code="const current = " + json.dumps(detail()) + ";\n" + r"""
const chart = current.results.charts[0];
const ticks = Array.from({length:256}, (_,i) => i);
const sparse = {...chart, axes: [{key:"x", values:ticks}, {key:"y", values:ticks}],
  points: [{coords:[0,0],value:-2}, {coords:[255,255],value:4}, {coords:[38,18],value:null}]};
const contradictory = {...chart, points:[...chart.points, {...chart.points[0], value:999}]};
const pane = FX.strategyResults({...current, results:{...current.results, charts:[contradictory, sparse]}});
main.append(pane);
assert.equal(pane.querySelectorAll(".result-sample").length, 2);
assert.equal(pane.querySelectorAll(".result-xtick").length, 256);
assert.equal(pane.querySelectorAll(".result-ytick").length, 256);
assert.ok(pane.querySelector(".result-unsampled"));
assert.equal(pane.querySelector("select"), null);
assert.ok(!text(pane).includes("999.00"));
const top = pane.querySelector('.result-sample[tabindex="0"]');
top.focus();
top.dispatchEvent(new Event("keydown",{key:"ArrowRight"}));
const chosen = document.activeElement;
assert.notEqual(chosen, top);
assert.ok(chosen.getAttribute("aria-label").includes("x = 0、y = 0"));
assert.equal(top.getAttribute("tabindex"), "-1");
chosen.dispatchEvent(new Event("keydown",{key:"ArrowUp"}));
assert.equal(document.activeElement, top);
""")


def test_legacy_selection_requiring_review_is_not_presented_as_current():
    run_dom("common.js", "strategy_results.js", code="const d = " + json.dumps(detail()) + ";\n" + r"""
const chart = d.results.charts[0];
chart.status = "review_required";
Object.assign(chart.points[0], {historical_selected: true, selected: false});
chart.points[1].depleted = true;
const pane = FX.strategyResults(d);
assert.ok(text(pane).includes("有組合耗盡餘額，原選中心待核實"));
assert.ok(text(pane.querySelector(".result-sample-readout")).includes("原選中心"));
assert.ok(!text(pane).includes("已選定高原中心"));
""")


def test_formal_slices_name_the_fixed_setting_and_keep_the_recorded_decision():
    run_dom("common.js", "strategy_results.js", code="const d = " + json.dumps(detail()) + ";\n" + r"""
const chart = {...d.results.charts[0], status:"first_batch_fail"};
const other = {...chart, fixed:{swing_window:20}, points:[{coords:[1,false], value:8, n_trades:40},
  {coords:[2,true], value:12, n_trades:105}]};
const pane = FX.strategyResults({...d, results:{...d.results, charts:[chart,other]}});
main.append(pane);
const menu = pane.querySelector("select");
assert.ok(text(pane.querySelector("label")).startsWith("固定 swing_window"));
assert.deepEqual(menu.options.map(text), ["15","20"]);
assert.ok(text(pane).includes("本批未找到合格高原"));
assert.ok(!text(pane).includes("高原中心"));
menu.value = "1";
menu.dispatchEvent(new Event("change"));
assert.equal(pane.querySelectorAll(".result-sample").length, 2);
assert.ok(text(pane.querySelector(".result-sample-readout")).includes("+12.00 pips"));
assert.ok(!text(pane.querySelector(".result-plot")).includes("1.25"));
""")


@pytest.mark.parametrize(("width", "theme"), [(1280, "dark"), (360, "light")])
def test_sample_navigation_slices_and_responsive_geometry(chromium, width, theme):
    from playwright.sync_api import expect

    page = chromium.new_page(viewport={"width": width, "height": 844}, reduced_motion="reduce")
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    try:
        page.set_content(f'<html lang="zh-Hant" data-theme="{theme}"><body><main id="main"></main></body></html>')
        for stylesheet in ("app.css", "strategy_results.css"):
            page.add_style_tag(path=STATIC / stylesheet)
        for script in ("common.js", "strategy_results.js"):
            page.add_script_tag(path=STATIC / "js" / script)
        page.evaluate("d => document.querySelector('main').append(FX.strategyResults(d))", detail())
        pane = page.get_by_role("region", name="本版回測與參數高原圖")
        expect(pane.get_by_role("link", name="查看回測明細")).to_have_attribute("href", "#/run/run-1")
        expect(pane.locator(".result-summary")).to_contain_text("55.5%")
        expect(pane.locator(".result-summary")).to_contain_text("2017-03-01 12:30:00 至 2020-01-01")
        readout = pane.locator(".result-sample-readout")
        expect(readout).to_contain_text("高原中心、預設基準")
        expect(readout.get_by_role("link")).to_have_attribute("href", "#/run/sample-run")
        chosen = pane.locator(".result-sample[aria-pressed=true]")
        chosen.focus()
        chosen.press("ArrowRight")
        expect(chosen).to_be_focused()
        expect(readout).to_contain_text("觀察期 = 3、限價開關 = 關")
        expect(readout).to_contain_text("每筆期望 0.00 pips")
        expect(readout.get_by_role("link")).to_have_count(0)
        chosen.press("ArrowUp")
        expect(readout).to_contain_text("-0.0003 pips")
        expect(pane.locator(".result-key")).to_contain_text(["無數值", "高原中心"])
        menu = pane.get_by_role("combobox", name="比較條件")
        menu.focus()
        menu.select_option("1")
        expect(menu).to_be_focused()
        expect(pane.locator(".result-sample")).to_have_count(12)
        expect(pane.locator(".result-ytick")).to_have_count(0)
        expect(pane.locator(".result-chart")).to_contain_text("正式高原待確認")
        expect(pane.locator(".result-marker")).to_have_count(0)
        expect(pane.locator(".result-legend")).to_contain_text("USD")
        chosen.focus()
        chosen.press("End")
        expect(chosen).to_be_focused()
        expect(readout).to_contain_text("+120.00 USD")
        assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
        scroll = pane.locator(".result-plot-scroll")
        if width == 360:
            assert scroll.evaluate("el => el.scrollLeft > 0 && el.scrollWidth > el.clientWidth")
        else:
            summary_box = pane.locator(".result-summary").bounding_box()
            plot_box = pane.locator(".result-chart").bounding_box()
            assert summary_box["x"] + summary_box["width"] <= plot_box["x"]
        assert errors == []
    finally:
        page.close()
