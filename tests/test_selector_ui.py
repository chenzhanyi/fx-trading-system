"""Live DOM of both read-only selector tabs, with local synthetic replies."""
from urllib.parse import parse_qs, urlsplit

import pytest

from fx.selector.rotation import simulate
from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401
from test_selector_rotation import SPEC, pool

STABILITY = "/api/selector/stability"
ROTATION = "/api/diag/selector-rotation"


@pytest.mark.parametrize("width", [390, 1280])
def test_symbol_median_and_trial_workflow(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    page.set_viewport_size({"width": width, "height": 844})
    urls = []
    page.on("request", lambda req: urls.append(req.url))
    year = {"mean_return": 0.999, "positive_month_share": 0.1, "codes": ["a"]}
    wf = {"ok": True, "verdict": "三組對照", "years": [2019], "random_draws": 1000, "fixed_codes": ["a"],
          "methods": {k: {"2019": dict(year, median_return=0.123)} for k in
                      ("top_k", "fixed", "equal_all", "random_k")}}
    reads[STABILITY] = {"candidates": 1, "ranking": [dict(code="a", rank=1, version=7, symbol="EURUSD",
                        metrics={}, reason="樣本")], "walk_forward": wf, "warnings": [], "skipped": [],
                        "symbols": ["EURUSD", "XAUUSD"], "symbol_counts": {"EURUSD": 1, "XAUUSD": 0}}
    reads[ROTATION] = {"available": [{"id": n, "symbol": "EURUSD"} for n in ("a", "b")] +
                        [{"id": "gold", "symbol": "XAUUSD"}], "warning": "僅供研究"}
    page.goto(ORIGIN + "/#/selector")
    expect(page.get_by_text("0.123", exact=True)).to_be_visible()
    expect(page.get_by_role("link", name="a · v7")).to_be_visible()
    assert not any(ROTATION in u for u in urls)
    page.get_by_label("品種", exact=True).select_option("EURUSD")
    expect(page.get_by_text("三組對照")).to_be_visible()
    assert any("symbol=EURUSD" in u for u in urls)
    tab = page.get_by_role("button", name="影子輪換試算")
    tab.focus()
    page.keyboard.press("Enter")
    run = page.get_by_role("button", name="執行唯讀試算")
    expect(run).to_be_disabled()
    inputs = page.locator(".selector-fields input")
    expect(inputs).to_have_count(4)
    for i in range(4):
        expect(inputs.nth(i)).to_have_value("")
    for box in page.locator(".selector-choices input").all():
        box.check()
    expect(run).to_be_enabled()
    run.click()
    assert not any(ROTATION + "?" in u for u in urls)
    for i, value in enumerate(["1", "1", "0", "0"]):
        inputs.nth(i).fill(value)
    reads[ROTATION] = simulate(pool(), SPEC)
    run.click()
    expect(page.get_by_text("累計淨點數")).to_be_visible()
    query = parse_qs(urlsplit(next(u for u in urls if ROTATION + "?" in u)).query)
    assert query == {"pipelines": ["a,b"], "min_trades": ["1"], "window": ["1"],
                     "buffer_pips": ["0"], "hold_days": ["0"]}
    page.get_by_text("檢視 4 次選取依據").click()
    expect(page.get_by_text("首次選取", exact=True)).to_be_visible()
    assert page.locator(".selector-body").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    inputs.first.fill("4")
    expect(page.get_by_text("累計淨點數")).to_have_count(0)
    page.get_by_label("試算品種").select_option("XAUUSD")
    expect(run).to_be_disabled()
    expect(page.get_by_text("這個品種目前少於兩條可讀管道。")).to_be_visible()
    page.get_by_role("button", name="調參段排名").click()
    expect(page.get_by_label("品種", exact=True)).to_have_value("EURUSD")
    assert not writes
