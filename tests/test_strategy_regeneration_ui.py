import pytest

from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401
from test_strategy_focus_ui import detail, item, prepare_regeneration


@pytest.mark.parametrize("width", [320, 1280])
def test_blocked_regeneration_explains_how_to_proceed_without_submitting(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    page.set_viewport_size({"width": width, "height": 850})
    code = "research_" + "a" * 30
    row = item(code, "other", "研究策略", "待確認")
    reads[f"/api/strategies/{code}"] = detail(row)
    reason = f"請先用 screen-upgrade 申報升版理由，指定 --version-id {code}_rg1:v1，並將理由文件提交 Git"
    path = prepare_regeneration(reads, code, blocked_reason=reason)
    page.goto(ORIGIN + "/#/strategies/" + code)
    page.get_by_role("button", name="重新生成", exact=True).click()
    panel = page.locator(".strategy-regenerate")
    expect(panel.get_by_role("status")).to_have_text(reason)
    expect(panel.get_by_role("button", name="確認並加入生成隊列")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    for button in panel.get_by_role("button").all():
        assert button.bounding_box()["x"] + button.bounding_box()["width"] <= width
    reads[path]["blocked_reason"] = None
    panel.get_by_role("button", name="重新核對").click()
    expect(panel.get_by_role("button", name="確認並加入生成隊列")).to_be_enabled()
    assert not writes
