"""影子列表的兩種視窗寬度均可核對負載、分派及排除證據。"""
import pytest
from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401


@pytest.mark.parametrize("width", [390, 1280])
def test_shadow_placement_explains_station_exclusion_without_dispatch(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    page.set_viewport_size({"width": width, "height": 844})
    reads.update({
        "/api/shadow": [],
        "/api/shadow/_auto": {"enabled": True, "total": {"count": 0, "cap": 4}},
        "/api/shadow/workers": {"workers": []},
        "/api/diag/shadow-overlap": {"available": [], "rows": [], "reasons": []},
        "/api/diag/shadow-placement": {
            "suggested_values": "建議值，未裁定", "budget_revision": "demo",
            "stations": [{"host": "試驗站", "volumes": [], "roles": [], "cpu_p95": 84,
                          "quotes": [{"symbol": "EURUSD", "source": "備援行情"}],
                          "research": 1, "research_slots": 2, "reservations": []}],
            "pipelines": [{"pipeline": "shadow-eu", "strategy": "歐盤突破", "version": 1,
                           "symbol": "EURUSD", "timeframe": "H1", "second_round": True,
                           "reasons": [], "ranked": [], "stations": [
                               {"host": "試驗站", "reasons": ["加入後處理器用量超過建議上限"], "volumes": []}
                           ]}],
        },
    })
    page.goto(ORIGIN + "/#/shadow")
    expect(page.get_by_role("heading", name="策略運行狀態")).to_be_visible()
    panel = page.get_by_role("region", name="工作站負載與影子分派預覽")
    panel.locator("summary", has_text="試驗站").click()
    expect(panel.get_by_text("EURUSD（備援行情）", exact=False)).to_be_visible()
    candidate = panel.locator("summary", has_text="歐盤突破")
    candidate.focus()
    page.keyboard.press("Enter")
    expect(panel.get_by_text("加入後處理器用量超過建議上限", exact=False)).to_be_visible()
    assert not writes
