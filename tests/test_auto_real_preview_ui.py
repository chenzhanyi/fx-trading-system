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


@pytest.mark.parametrize("width", [390, 1280])
def test_same_login_conflict_does_not_label_old_mode_or_hide_stop(console, width):
    from playwright.sync_api import expect
    from fx.web.packages import gateway_view

    page, reads, _, writes = console
    page.set_viewport_size({"width": width, "height": 820})
    reads["/api/live-mounts"] = {"accounts": [], "mounts": [], "candidates": []}
    reads["/api/diag/auto-real-preview"] = {"cutoff": None, "errors": [], "candidates": []}
    gateway = gateway_view({"current": True, "login": 123456, "trade_mode": "demo",
                            "gate_reasons": ["最近一份 EA 快照帳戶身份不符：EA 的服務器 Other 不在白名單（Demo）"]})
    reads["/api/packages"] = {"has_key": False, "workstations": [
        {"id": "windows-office", "label": "辦公室工作站", "gateway": gateway,
         "alerts": [gateway["new_risk_block"]], "entries": [], "checks": [], "events": [], "drafts": []}]}
    page.goto(ORIGIN + "/#/real")
    expect(page.get_by_text("已停止送單", exact=True)).to_be_visible()
    expect(page.get_by_text("伺服器不符 123456", exact=True)).to_be_visible()
    expect(page.get_by_text("模擬帳戶 123456", exact=True)).to_have_count(0)
    expect(page.get_by_text("請切回原伺服器", exact=False)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not writes
