"""使用本地頁面與虛擬資料，驗證已移出設定的舊回測仍能查看十字線圖例。"""
import pytest
from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401


@pytest.mark.parametrize("width", [390, 1280])
@pytest.mark.parametrize("symbol,pip", [("OLDPAIR", 0.0001), ("EURUSD", 0.0001), ("XAUUSD", 0.01)])
def test_run_crosshair_with_historical_symbol(console, width, symbol, pip):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    page.set_viewport_size({"width": width, "height": 850})
    t = [1704067200 + i * 60 for i in range(120)]
    bars = {"t": t, "ct": [s + 60 for s in t], "data_start": t[0], "limit_end": t[-1] + 60, "n": len(t)}
    for field, price in (("o", 1.1), ("c", 1.12), ("h", 1.13), ("l", 1.09)):
        bars["b" + field] = [price] * len(t)
        bars["a" + field] = [price + 2 * pip] * len(t)
    path = "/api/runs/old-run"
    reads.update({
        "/api/meta": {"timeframes": ["M1"], "symbols": {"EURUSD": {"digits": 5, "pip_size": 0.0001},
                                                        "XAUUSD": {"digits": 3, "pip_size": 0.01}}},
        path: {"params": {"symbol": symbol, "timeframe": "M1", "strategy": "demo", "start": "2024-01-01",
                          "end": "2024-01-02"}, "strategy": {"title": "回測樣本"}, "segment": "tune"},
        path + "/trades": {"trades": [{"trade_id": 1, "direction": "long", "lots": 0.1,
                                       "entry_time": "2024-01-01T00:50:00Z", "entry_price": 1.1,
                                       "exit_time": "2024-01-01T01:10:00Z", "exit_price": 1.12,
                                       "exit_reason": "target", "pnl_usd": 2, "pnl_pips": 2}]},
        path + "/rejects": {"rejects": []}, path + "/orders": {"orders": []}, "/api/bars": bars,
    })
    page.goto(ORIGIN + "/#/run/old-run")
    page.wait_for_function("window.FX?.debug?.bars().n === 120")
    chart = page.locator(".chart-wrap .chart")
    chart.scroll_into_view_if_needed()
    page.wait_for_function("""() => {
        const scale = FX.debug.chart.timeScale(), r = scale.getVisibleLogicalRange();
        return r && r.from <= 50 && r.to >= 70 && scale.width() / (r.to - r.from + 1) >= 5;
    }""")
    box = chart.bounding_box()
    page.mouse.move(box["x"] + box["width"] * 0.43, box["y"] + 140)
    legend = page.locator(".chart-wrap .legend")
    expect(legend).to_contain_text("開 1.1")
    expect(legend).to_contain_text("高 1.13")
    expect(legend).to_contain_text("低 1.09")
    expect(legend).to_contain_text("收 1.12")
    expect(legend).to_contain_text("點差 2.0 點")
    assert not writes
