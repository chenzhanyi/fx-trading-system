"""展開篩選紀錄後，用實際圖表套件檢查整段曲線和分界位置。"""
from datetime import datetime, timedelta, timezone

import pytest

from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401
from test_screen_chart_frontend import _chart
from test_screen_detail_focus_ui import BASE, JOB, arrange


def _history(reads, kind, period):
    arrange(reads)
    reads[JOB].update(record_state="current", eligible=False, recovery=None)
    reads[BASE].update(record_state="current", record={"version": 3, "ruleset_id": "two_round_v2",
        "stopped_at": "1", "passed": False, "gates": {"1": {"status": "fail", "n_trades": 678}}})
    data = _chart(kind, period)
    data["code"] = "alpha"
    if period == "tune":
        data["period"]["end_exclusive"] = "2021-01-01T00:00:00Z"
        data["boundary"]["time"] = data["period"]["end_exclusive"]
        if kind == "A":
            data["boundary"]["label"] = "調參／驗證分界"
    start = datetime(2015, 1, 1, tzinfo=timezone.utc)
    days = 4 if period == "development" else 3
    stamps = [(start + timedelta(days=days*i)).isoformat() for i in range(679)]
    data["pips"] = [{"time": stamp, "cum_pips": i * 1.1, "drawdown_pips": i % 17}
                    for i, stamp in enumerate(stamps)]
    data["risk_sim"] = {"points": [{"time": stamp, "equity": 10000 + i} for i, stamp in enumerate(stamps)],
                        "final": 10678, "max_drawdown_pct": 0}
    reads[BASE + "/chart"] = data
    return data


def _check_layout(page, data):
    # The real library can render valid canvases while squeezing 679 points into a single pixel.
    page.wait_for_function("""data => {
      const plots = window.historyPlots;
      if (plots.length !== 3) return false;
      return plots.every(({box, chart}, i) => {
        const scale = chart.timeScale(), w = scale.width();
        const left = scale.timeToCoordinate(Date.parse(data.first)/1000);
        const right = scale.timeToCoordinate(Date.parse(data.last)/1000);
        if (w < 100 || w > box.clientWidth || left == null || right == null ||
            Math.abs(left) > 3 || Math.abs(right - w) > 3) return false;
        if (i === 2) return true;
        const edge = box.parentElement.querySelector(".screen-history-edge");
        const x = data.internal ? scale.timeToCoordinate(Date.parse(data.boundary)/1000) : w;
        return x > 0 && !edge.hidden && Math.abs(edge.offsetLeft - box.clientLeft - x) <= 1;
      });
    }""", arg={"first": data["pips"][0]["time"], "last": data["pips"][-1]["time"],
               "internal": data["period"]["id"] == "development", "boundary": data["boundary"]["time"]})
    label = page.locator(".screen-history-edge-label")
    assert label.count() == 1
    assert data["boundary"]["label"] in label.inner_text()
    assert label.evaluate("""el => {
      const r = el.getBoundingClientRect();
      return r.width > 120 && r.height < 64 && r.left >= 0 && r.right <= innerWidth &&
        r.bottom <= document.querySelector('.screen-history-plot').getBoundingClientRect().top &&
        document.documentElement.scrollWidth <= innerWidth;
    }""")


@pytest.mark.parametrize("kind,period", [("B", "tune"), ("A", "development"), ("A", "tune"), ("legacy", "tune")])
def test_chart_fits_full_history_on_expand_resize_and_reopen(console, kind, period):
    page, reads, _, writes = console
    data = _history(reads, kind, period)
    page.set_viewport_size({"width": 1370, "height": 800})
    page.goto(ORIGIN + "/#/screen/alpha")
    fold = page.locator(".screen-chart-fold > summary")
    fold.wait_for()
    page.evaluate("""() => {
      const api = window.LightweightCharts;
      window.historyPlots = [];
      window.LightweightCharts = {...api, createChart(box, options) {
        const chart = api.createChart(box, options);
        window.historyPlots.push({box, chart, width: box.clientWidth});
        return chart;
      }};
    }""")
    if kind == "legacy":
        pending = []
        page.route("**" + BASE + "/chart", lambda route: pending.append(route))
        with page.expect_request("**" + BASE + "/chart"):
            fold.click()
        fold.click()
        pending.pop().fulfill(json=data)
        page.locator(".screen-history-plot").first.wait_for(state="attached")
        assert page.evaluate("historyPlots.length") == 0
    fold.click()
    _check_layout(page, data)
    assert page.evaluate("historyPlots.every(p => p.width > 0)")
    page.set_viewport_size({"width": 390, "height": 844})
    _check_layout(page, data)
    fold.click()
    page.set_viewport_size({"width": 320, "height": 844})
    fold.click()
    _check_layout(page, data)
    assert writes == []
