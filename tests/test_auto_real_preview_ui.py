"""Inspect the real page and its daily assessment without exposing any write endpoint."""
import pytest
from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401


@pytest.mark.parametrize("width", [390, 1280])
def test_read_candidate_and_expanded_diff_at_both_widths(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    page.set_viewport_size({"width": width, "height": 820})
    reads["/api/live-mounts"] = {"accounts": [], "mounts": [], "candidates": []}
    reads["/api/packages"] = {"workstations": []}
    path = "/api/diag/auto-real-preview"
    reads[path] = {"cutoff": "2020-01-01T00:00:00Z", "errors": [], "candidates": [{
        "strategy": "測試甲 v1", "pipeline": "測試影子", "workstation": "試驗站", "server": "試驗伺服器", "passed": False,
        "checks": [{"key": "drawdown", "label": "逐根含浮動最大回撤", "threshold": "≤ 3%", "value": 4,
                    "source": "完整影子帳", "passed": False}],
        "draft": {"base_version": 2, "base_sha256": "a"*64, "changes": [
                     {"field": "測試影子.entry_cap", "before": None, "after": {"max_lots": .01}}],
                  "fields": [{"field": "測試乙.magic", "same": True, "before_sha256": "b"*64, "after_sha256": "b"*64}]}
    }]}
    page.goto(ORIGIN + "/#/real")
    section = page.locator("#auto-real-preview")
    expect(section.get_by_text("只供查看，不會下單", exact=False)).to_be_visible()
    section.locator("summary", has_text="測試甲 v1").click()
    expect(section.get_by_text("逐根含浮動最大回撤", exact=True)).to_be_visible()
    expect(section.get_by_text("完整影子帳", exact=True)).to_be_visible()
    section.get_by_text("檢視整包逐欄核對", exact=True).click()
    expect(section.get_by_text("測試乙 · 下單編號", exact=True)).to_be_visible()
    reads[path] = {"cutoff": None, "errors": [], "candidates": []}
    section.get_by_role("button", name="重新讀取評估").click()
    expect(section.get_by_text("等待每日評估。")).to_be_visible()
    assert not writes
