"""Exercise the generation verdict and its next steps without dispatching real work."""
import pytest

from test_genflow_service_ui import ORIGIN, RUNNING, chromium, console, gen_list  # noqa: F401
from test_strategy_focus_ui import detail, item, prepare_regeneration


CODE = "yt_gold_entry_i01"
GEN = "/api/gen/" + CODE


def stopped():
    return {
        "code": CODE, "name": "長盤整突破與雙底／雙頂頸線策略", "symbol": "XAUUSD", "tf_hint": None,
        "state": "frozen", "state_label": "已凍結", "state_note": "範圍 10–20，接著自動登記調參",
        "zero_trades": True, "auto_freeze": True, "actions": {},
        "expected": {"owner": "flow-a", "tasks": {CODE: {"revision": "a"}}}, "generation_service": RUNNING,
        "verify": {"passed": True, "n_trades": 0, "range": ["2017-01-01", "2020-01-01"]},
        "review": {"overall": "校驗區間零成交，已跳過成交抽查", "verdicts": []},
        "lint": {"ok": True, "errors": [], "n_warnings": 0}, "sheet": "## 策略\natr_period 10–20",
        "formal_progress": {"group": "other", "subgroup": "淘汰", "version": 2, "can_explore": True,
                            "symbol": "XAUUSD", "timeframe": "M15", "label": "首批調優未通過",
                            "reason": "首批沒有找到表現穩定的參數組合，本版不會自動送篩。",
                            "action": "查看調優紀錄", "href": f"#/screen/{CODE}?view=tuning"},
    }


@pytest.mark.parametrize("width", [320, 390, 1360, 1920, 2560])
def test_stopped_strategy_shows_one_verdict_and_opens_manual_comparison(console, width):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    page.set_viewport_size({"width": width, "height": 825})
    task = reads[GEN] = stopped()
    row = detail(item(CODE, "other", task["name"], "首批調優未通過"))
    reads["/api/strategies/" + CODE] = dict(row, symbol="XAUUSD", timeframe="M15",
                                             freeze={"status": "frozen", "version": 2}, focus=task["formal_progress"])
    api = "/api/optimize/" + CODE
    batch = {"id": "123456789abc", "strategy": CODE, "mode": "manual_deep", "basis": "usd",
             "status": "queued", "version": 2, "cases": [], "start": "2015-01-01", "end": "2021-01-01"}
    replies[api] = batch
    reads[api + "/" + batch["id"]] = batch
    reads[api] = {"strategy": CODE, "symbol": "XAUUSD", "version": 2, "tf": "M15", "timeframes": ["M15"],
                  "sheet_sha256": "a" * 64, "code_sha256": "b" * 64, "manual_deep_max_cases": 256,
                  "start": "2015-01-01", "end": "2021-01-01",
                  "params": [{"name": "atr_period", "default": 14, "lo": 10, "hi": 20, "is_int": True}]}
    page.goto(ORIGIN + "/#/gen/" + CODE)
    main = page.locator("main")
    expect(main.get_by_role("heading", name=task["name"])).to_be_visible()
    expect(main.locator(".gen-screen-next h3")).to_have_text("v2 · 已淘汰 · 首批調優未通過")
    expect(main.locator(".gen-heading .sub")).to_have_text("XAUUSD · M15")
    expect(main.get_by_role("link", name="查看調優紀錄")).to_have_attribute("href", f"#/screen/{CODE}?view=tuning")
    visible = main.inner_text()
    for old in ("已凍結", "待優化", "自動登記", "atr_period", "2017-01-01", "跳過成交抽查", "按原文"):
        assert old not in visible
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if width >= 1360:
        # The console already centers and limits main. Its content edges are the page edges.
        assert main.evaluate("""el => {
          const box = el.getBoundingClientRect(), style = getComputedStyle(el);
          const left = box.left + parseFloat(style.paddingLeft);
          const right = box.right - parseFloat(style.paddingRight);
          const rect = selector => el.querySelector(selector).getBoundingClientRect();
          return [".gen-heading", ".gen-verdict", ".gen-records"].every(selector => {
            const r = rect(selector);
            return Math.abs(r.left - left) <= 1 && Math.abs(r.right - right) <= 1;
          }) && Math.abs(rect(".gen-heading .toolbar").right - right) <= 1;
        }""")
    checks = main.get_by_text("校驗、抽查與格式檢查", exact=True)
    checks.click()
    assert "0 筆成交" in main.inner_text() and "跳過成交抽查" in main.inner_text()
    checks.click()
    main.get_by_role("link", name="手動調優").click()
    expect(page).to_have_url(f"{ORIGIN}/#/strategies/{CODE}?view=manual-deep&version=2")
    panel = main.locator(".optimize-panel")
    expect(panel.get_by_role("button", name="手動深度")).to_have_attribute("aria-pressed", "true")
    panel.get_by_label("atr_period 候選值").fill("10,20")
    submit = panel.get_by_role("button", name="提交 3 組深度回測")
    page.once("dialog", lambda dialog: dialog.dismiss())
    submit.click()
    assert not writes
    # The browser fixture intercepts the confirmed submission. No formal screening or validation request.
    page.once("dialog", lambda dialog: dialog.accept())
    submit.click()
    expect(panel.get_by_text("批次已加入隊列。")).to_be_visible()
    assert len(writes) == 1
    path, body = writes[0]
    assert path == api and body["mode"] == "manual_deep" and body["expected_version"] == 2
    assert body["values"] == {"atr_period": [10, 20]} and body["expected_sheet_sha256"] == "a" * 64
    assert body["start"] == "2015-01-01" and body["end"] == "2021-01-01"


@pytest.mark.parametrize("change", [{"version": 3}, {"manual_deep_max_cases": None}, {"params": [{"fixed": True}]}])
def test_stale_manual_link_never_falls_back_to_another_version_or_auto(console, change):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    reads["/api/strategies/" + CODE] = detail(item(CODE, "other", "策略", "首批調優未通過"))
    reads["/api/optimize/" + CODE] = {"strategy": CODE, "version": 1, "params": [{"fixed": False}],
                                      "manual_deep_max_cases": 256, **change}
    page.goto(f"{ORIGIN}/#/strategies/{CODE}?view=manual-deep&version=1")
    panel = page.locator(".optimize-panel")
    expect(panel.get_by_role("link", name="返回策略生成")).to_have_attribute("href", f"#/gen/{CODE}")
    expect(panel.get_by_role("button")).to_have_count(0)
    assert not writes


def test_regenerate_stays_separate_from_progress_refresh_and_stale_data(console):
    from playwright.sync_api import expect

    page, reads, replies, writes = console
    page.set_viewport_size({"width": 390, "height": 825})
    task = reads[GEN] = stopped()
    path = prepare_regeneration(reads, CODE, needs_text=True, symbol="XAUUSD", symbols=["XAUUSD"])
    replies[path] = {"code": CODE + "_rg1", "queued": True}
    page.goto(ORIGIN + "/#/gen/" + CODE)
    main = page.locator("main")
    main.get_by_role("button", name="重新生成").click()
    text = main.get_by_label("策略思路")
    text.fill("補充原始策略說明")
    task["formal_progress"]["can_explore"] = False
    page.clock.fast_forward(15100)
    expect(main.get_by_role("link", name="手動調優")).to_have_count(0)
    expect(text).to_have_value("補充原始策略說明")
    reads[GEN] = (503, {"error": "生成服務暫停"})
    page.clock.fast_forward(15100)
    expect(main.locator(".gen-screen-next h3")).to_contain_text("待確認")
    expect(main.get_by_role("button", name="重新生成")).to_have_count(0)
    expect(text).to_be_hidden()
    reads[GEN] = task
    page.clock.fast_forward(15100)
    expect(text).to_be_visible()
    assert not writes
    main.get_by_role("button", name="確認並加入生成隊列").click()
    expect(main.get_by_role("link", name="查看新任務")).to_have_attribute("href", f"#/gen/{CODE}_rg1")
    assert len(writes) == 1 and writes[0][0] == path
    assert writes[0][1]["text"] == "補充原始策略說明" and writes[0][1]["revision"] == "file_a"


def test_zero_trades_never_adds_an_optimization_task_to_the_generation_list(console):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    task = stopped()
    reads["/api/gen"] = gen_list([task], task["expected"])
    page.goto(ORIGIN + "/#/gen")
    main = page.locator("main")
    expect(main.get_by_text("目前沒有需要處理的作業")).to_be_visible()
    main.get_by_role("combobox", name="其他分類").select_option("frozen")
    expect(main.get_by_text(task["name"], exact=True)).to_be_visible()
    expect(main.locator('.gen-table tbody [data-field="state_label"]')).to_have_text("已凍結")
    assert "待優化" not in main.inner_text() and not writes
