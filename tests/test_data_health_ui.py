"""以攔截的 API 驗收歷史數據頁，絕不實際拉取行情。"""
import pytest

from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401

DATA, QUALITY, PULL = "/api/data", "/api/data/quality", "/api/operations/pull"
SYMBOLS = ("EURUSD", "XAUUSD")


def setup_page(console, width=1280):
    page, reads, replies, writes = console
    page.set_viewport_size({"width": width, "height": 844})
    page.add_init_script("localStorage.setItem('fx.tz', 'utc')")
    reads[DATA] = {
        "symbols": {s: {"pip_size": .01} for s in SYMBOLS},
        "timeframes": ["M1"], "segments": {"holdout": ["2024-01-01", None]}, "commands": [],
        "market_feed": {"routes": [{"symbol": s, "state": "primary", "current_source": "fxcm-usdreal03"} for s in SYMBOLS]},
        "coverage": {s: {"state": "latest", "last_closed": "2026-12-16T22:15:00Z"} for s in SYMBOLS},
        "inventory": {s: {"M1": {"files": 2, "years": [2025, 2026], "rows": 4438048,
                                 "sources": {"archive": 76, "oanda": 24}, "segments": {}}} for s in SYMBOLS},
    }
    reads[QUALITY] = {"state": "idle", "stale": False, "computed_at": "2026-12-16T22:15:00Z",
                      "result": {"gap_minutes": 30, "symbols": {
                          s: {"years": {"2026": {"rows": 4438048}}, "segments": {}, "pip_size": .01, "issues": []}
                          for s in SYMBOLS}}}
    reads["/api/data/spread-reports"] = {"reports": []}
    return page, reads, replies, writes


def visit(page):
    page.goto(ORIGIN + "/#/data")
    page.locator(".history-row").last.wait_for()
    return page.locator(".history-page")


@pytest.mark.parametrize("width", [320, 390, 768, 1280])
def test_history_first_glance_keyboard_timezone_and_long_label(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = setup_page(console, width)
    reads[DATA]["market_feed"]["routes"][1] = {"symbol": "XAUUSD", "state": "stale", "reason": "heartbeat_timeout",
                                             "last_source": "fxcm-usddemo02"}
    view = visit(page)
    eur, gold = view.locator("article").all()
    expect(eur).to_contain_text("未發現缺漏")
    assert all(text in eur.inner_text() for text in ("正常", "FXCM Real03", "已補齊至最新", "2026-12-16 22:15"))
    assert "待確認" in gold.inner_text() and "斷線" not in gold.inner_text() and "Demo02" not in gold.inner_text()
    expect(view.get_by_role("button", name="更新行情與 COT")).to_have_count(1)
    assert not any(t in view.inner_text() for t in ("文件年份", "4,438,048", "M1", "76%", "三段分界", "調參段",
                                                     "重新計算", "尚無近期採用記錄", "點差", "終端機", "補到最近"))
    assert view.locator("table:visible").count() == 0
    assert view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    expect(view.locator("article").last).to_be_in_viewport(ratio=.99)
    summary = view.get_by_text("查看底層文件與根數明細", exact=True)
    summary.focus()
    summary.press("Enter")
    expect(view.get_by_text("文件與根數", exact=True)).to_be_visible()
    expect(view.get_by_text("尚無近期採用記錄", exact=True)).to_be_visible()
    assert view.locator(".market-feed-status .datarow").last.evaluate("""row => {
      const label = row.querySelector('.badge').getBoundingClientRect(), text = row.lastElementChild.getBoundingClientRect();
      return label.right <= text.left || label.bottom <= text.top;
    }""")
    assert view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    summary.press("Space")
    assert view.locator("table:visible").count() == 0
    assert writes == []


@pytest.mark.parametrize("width", [320, 390])
def test_history_issues_and_sources_only_when_confirmed(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = setup_page(console, width)
    reads[DATA]["coverage"]["EURUSD"] = {"state": "lagging", "lag_minutes": 13 * 1440}
    reads[DATA]["market_feed"]["routes"] = [
        {"symbol": "EURUSD", "state": "backup", "current_source": "fxcm-usddemo02", "reason": "broker_disconnected"},
        {"symbol": "XAUUSD", "state": "stale", "reason": "broker_disconnected"}]
    reads[QUALITY]["result"]["symbols"]["EURUSD"]["issues"] = [
        {"kind": "gap", "start": "2025-01-02T03:40Z", "end": "2025-01-02T12:00Z"},
        {"kind": "price", "start": "2024-12-01T19:55Z", "end": "2024-12-02T13:15Z"}]
    view = visit(page)
    eur, gold = view.locator("article").all()
    expect(eur).to_contain_text("有缺口及異常")
    assert all(s in eur.inner_text() for s in ["落後 13 天", "建議補齊", "降級", "Demo02", "2025-01-02 03:40 – 12:00"])
    assert "斷線" in gold.inner_text() and "斷線" not in eur.inner_text()
    eur.locator("summary").click()
    expect(eur).to_contain_text("2024-12-01 19:55")
    clocks = eur.locator(".history-ranges time")
    expect(clocks).to_have_count(2)
    assert clocks.evaluate_all("""items => items.every(t =>
      t.offsetHeight <= Math.ceil(parseFloat(getComputedStyle(t).lineHeight)))""")
    assert view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    assert writes == []



@pytest.mark.parametrize("failure", ["stale", "failed", "unreadable"])
def test_expired_or_failed_quality_never_claims_healthy(console, failure):
    from playwright.sync_api import expect

    page, reads, replies, writes = setup_page(console)
    valid = reads[QUALITY]
    if failure == "unreadable":
        reads[QUALITY] = (500, {"error": "private-log-detail"})
    elif failure == "failed":
        reads[QUALITY] = {**valid, "state": "failed", "error": "private-log-detail"}
    else:
        reads[QUALITY] = {**valid, "stale": True}
    view = visit(page)
    if failure == "unreadable":
        retry = view.get_by_role("button", name="重試完整性檢查")
        expect(retry).to_be_visible()
        assert "private-log-detail" not in view.inner_text()
        reads[QUALITY] = valid
        retry.click()
        expect(view.locator(".history-result")).to_contain_text("無需操作")
        assert writes == []
        return
    expect(view.get_by_role("button", name="前往完整性檢查")).to_be_visible()
    assert "未發現缺漏" not in view.inner_text() and "private-log-detail" not in view.inner_text()
    assert writes == []
    view.get_by_role("button", name="前往完整性檢查").click()
    recalc = view.get_by_role("button", name="重新計算")
    expect(recalc).to_be_focused()
    reads[QUALITY] = {"state": "running", "result": None}
    recalc.click()
    expect(view.locator(".history-row").first).to_contain_text("檢查中")
    reads[QUALITY] = valid
    page.clock.fast_forward(1700)
    expect(view.locator(".history-result")).to_contain_text("無需操作")
    assert writes == [(QUALITY, {})]


def test_update_disables_repeat_click_retries_read_and_refreshes_both_conclusions(console):
    from playwright.sync_api import expect

    page, reads, replies, writes = setup_page(console)
    reads[DATA]["coverage"]["XAUUSD"] = {"state": "lagging", "lag_minutes": 80}
    replies[PULL] = {"accepted": True, "state": "running", "cycle_id": "cycle1"}
    reads["/api/operations"] = (503, {"error": "temporary"})
    view = visit(page)
    button = view.get_by_role("button", name="更新行情與 COT")
    expect(view.locator(".history-row").last).to_contain_text("落後 1 小時")
    button.evaluate("b => { b.click(); b.click(); }")
    expect(button).to_be_disabled()
    progress = view.locator(".history-progress")
    expect(progress).to_contain_text("正在更新")
    page.clock.fast_forward(1600)
    expect(progress).to_contain_text("正在重試")
    assert writes == [(PULL, {})]
    reads["/api/operations"] = {"pull": {"state": "running", "cycle_id": "cycle1"}}
    page.clock.fast_forward(5200)
    expect(progress).to_contain_text("正在更新")
    reads["/api/operations"] = {"pull": {"state": "completed", "cycle_id": "cycle1"}}
    reads[DATA]["coverage"]["XAUUSD"] = {"state": "latest", "last_closed": "2026-12-16T22:20Z"}
    reads[QUALITY]["stale"] = True
    page.clock.fast_forward(3300)
    expect(progress).to_contain_text("更新完成")
    expect(view.locator(".history-row").last).to_contain_text("22:20")
    expect(view.locator(".history-row").last).to_contain_text("檢查已過期")
    expect(button).to_be_enabled()
    assert writes == [(PULL, {}), (QUALITY, {})]


def test_existing_update_and_failed_post_do_not_trigger_another_job(console):
    from playwright.sync_api import expect

    page, reads, replies, writes = setup_page(console)
    reads[DATA]["pull"] = {"state": "running", "cycle_id": "other"}
    reads[QUALITY]["stale"] = True
    view = visit(page)
    button = view.get_by_role("button", name="更新行情與 COT")
    expect(button).to_be_disabled()
    reads[DATA]["pull"] = {"state": "completed_with_errors", "cycle_id": "other",
                           "steps": [{"id": "oanda_history", "state": "completed"}]}
    reads["/api/operations"] = {"pull": reads[DATA]["pull"]}
    page.clock.fast_forward(1800)
    expect(view.locator(".history-progress")).to_contain_text("部分更新失敗")
    expect(button).to_be_enabled()
    assert writes == []
    replies[PULL] = (503, {"error": "private-log-detail"})
    button.click()
    expect(view.locator(".history-progress")).to_contain_text("未能送出")
    expect(button).to_be_enabled()
    assert "private-log-detail" not in view.inner_text()
    assert writes == [(PULL, {})]


def test_feed_closed_and_tz_changes_preserve_disclosure(console):
    from playwright.sync_api import expect

    page, reads, _, writes = setup_page(console, 768)
    reads[DATA]["market_feed"]["routes"][1].update(state="closed", current_source=None)
    view = visit(page)
    expect(view.locator(".history-result")).to_contain_text("無需操作")
    expect(view.locator("article").last).to_contain_text("休市")
    page.locator("#tz").select_option("local")
    expect(view.locator(".history-zone")).to_have_text("本地時間")
    expect(view.locator(".history-details")).not_to_have_attribute("open", "")
    assert writes == []


def test_incomplete_coverage_and_failed_read_preserve_retry_and_no_false_green(console):
    from playwright.sync_api import expect

    page, reads, _, writes = setup_page(console, 390)
    valid = reads[DATA]
    reads[DATA] = (500, {"error": "internal-only"})
    page.goto(ORIGIN + "/#/data")
    view = page.locator(".history-page")
    expect(view.locator(".history-result")).to_contain_text("暫時無法讀取")
    assert "internal-only" not in view.inner_text()
    valid["inventory"]["XAUUSD"]["M1"]["bad_files"] = 1
    valid["coverage"]["XAUUSD"] = {"state": "unreadable"}
    valid["coverage"]["EURUSD"] = {"state": "incomplete"}
    reads[DATA] = valid
    view.get_by_role("button", name="重試", exact=True).click()
    expect(view.locator(".history-row").first).to_contain_text("部分週期未更新")
    expect(view.locator(".history-row").last).to_contain_text("文件無法讀取")
    assert "未發現缺漏" not in view.locator(".history-row").last.inner_text()
    assert "已補齊至最新" not in view.inner_text() and writes == []


@pytest.mark.parametrize("width", [320, 1280])
def test_offline_archive_and_live_drill_have_distinct_health(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = setup_page(console, width)
    data = reads[DATA]
    data["market_feed"]["routes"][0].update(state="stale", reason="heartbeat_timeout", current_source=None)
    data["connections"] = {"devices": [
        {"id": "windows-office", "station": "normal", "feed": "paused", "interfaces": []},
        {"id": "windows-mt4", "station": "normal", "feed": "partial", "interfaces": [
            {"source": "fxcm-usddemo02", "reason": "broker_down"},
            {"source": "fxcm-usdreal03", "reason": "online"}]}]}
    data["tracking"] = {"oanda": "normal", "symbols": {
        s: {"enabled": s != "USDJPY", "can_update": True, "state": "watching" if s != "USDJPY" else "offline"}
        for s in ("EURUSD", "XAUUSD", "USDJPY")}}
    data["inventory"]["EURUSD"]["M1"]["last_source"] = "oanda"
    data["symbols"]["USDJPY"] = {"history_only": True, "pip_size": .01}
    data["inventory"]["USDJPY"] = data["inventory"]["XAUUSD"]
    data["coverage"]["USDJPY"] = {"state": "archived", "first_year": 2015, "last_year": 2023}
    stats = reads[QUALITY]["result"]["symbols"]
    stats["XAUUSD"].update(summary={"closed": 2, "review": 1, "gaps": 0},
                           audit=[{"source": "FXCM", "status": "review", "start": "2015-06-30T22:00Z",
                                   "end": "2015-07-01T00:44Z", "events": ["閏秒特別時段"]}])
    stats["USDJPY"] = {**stats["EURUSD"], "issues": [{"kind": "gap", "start": "2015-05-06T12:32Z",
                                                      "end": "2015-05-06T13:34Z"}]}
    view = visit(page)
    expect(view.locator(".history-links")).to_contain_text("演練暫停")
    expect(view.locator(".history-links")).to_contain_text("家用")
    expect(view.locator(".history-device")).to_have_count(3)
    expect(view.locator(".history-device").nth(1)).to_contain_text("部分異常")
    assert "demo02" not in view.inner_text().lower() and "real03" not in view.inner_text().lower()
    expect(view.locator(".history-links")).to_contain_text("OANDA")
    eur, gold = view.locator("article").all()
    assert "即時接收" not in view.inner_text() and "上次收到" not in view.inner_text()
    expect(eur).to_contain_text("OANDA · 2026-12-16 22:15")
    expect(gold).to_contain_text("休市待核實")
    assert "未發現缺漏" not in gold.inner_text()
    saved = view.locator(".history-archive")
    expect(saved).to_contain_text("年度檔齊備")
    expect(saved).to_contain_text("1 段缺報價")
    assert "待確認" not in saved.inner_text() and "落後" not in saved.inner_text()
    saved.locator("summary").click()
    expect(saved.get_by_text("2015-05-06 12:32", exact=True)).to_be_visible()
    assert "閏秒" not in view.inner_text() and "76%" not in view.inner_text()
    assert view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    view.locator(".history-details > summary").click()
    expect(view.locator(".history-terminal").last).to_contain_text("fxcm-usddemo02")
    view.locator(".history-review summary").click()
    expect(view.get_by_text("閏秒特別時段", exact=False)).to_be_visible()
    assert writes == []


@pytest.mark.parametrize("width", [320, 1280])
def test_two_way_mode_toggle_rollback_and_no_active_symbols(console, width):
    from playwright.sync_api import expect

    page, reads, replies, writes = setup_page(console, width)
    data = reads[DATA]
    endpoint = DATA + "/tracking"
    modes = {"EURUSD": {"enabled": False, "can_update": True, "state": "offline"},
             "XAUUSD": {"enabled": False, "can_update": True, "state": "offline"}}
    data["tracking"] = {"oanda": "unknown", "symbols": modes}
    for s in modes:
        data["coverage"][s] = {"state": "archived", "first_year": 2015, "last_year": 2023}
    page.goto(ORIGIN + "/#/data")
    view = page.locator(".history-page")
    up = view.get_by_role("button", name="EURUSD 加入自動更新")
    expect(up).to_be_visible()
    expect(view.locator("article")).to_have_count(0)
    replies[endpoint] = (500, {"error": "hidden-error"})
    up.click()
    expect(view).to_contain_text("切換失敗")
    expect(up).to_be_enabled()
    assert "hidden-error" not in view.inner_text()
    replies[endpoint] = {"symbol": "EURUSD", "enabled": True}
    modes["EURUSD"].update(enabled=True, state="backfill")
    data["coverage"]["EURUSD"] = {"state": "lagging", "lag_minutes": 999}
    up.evaluate("el => {el.click(); el.click()}")
    down = view.get_by_role("button", name="EURUSD 移至離線")
    expect(down).to_be_enabled()
    expect(view.locator("article")).to_contain_text("正在補齊")
    assert view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    modes["EURUSD"].update(enabled=False, state="offline")
    data["coverage"]["EURUSD"] = {"state": "archived"}
    replies[endpoint] = {"symbol": "EURUSD", "enabled": False}
    down.click()
    expect(up).to_be_enabled()
    expect(view.locator("article")).to_have_count(0)
    assert writes == [(endpoint, {"symbol": "EURUSD", "enabled": enabled}) for enabled in [True, True, False]]


@pytest.mark.parametrize("width", [320, 1280])
def test_history_shows_oanda_auth_failure_without_hiding_available_history(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = setup_page(console, width)
    reads[DATA]["tracking"] = {
        "oanda": "error", "running": True, "oanda_auth_failed": True,
        "symbols": {s: {"enabled": True, "can_update": True, "state": "retry"} for s in SYMBOLS},
    }
    view = visit(page)
    expect(view).to_contain_text("請檢查 OANDA 行情金鑰")
    expect(view.locator(".history-links")).to_contain_text("授權失敗")
    expect(view.get_by_role("button", name="查看 EURUSD 近期行情")).to_be_visible()
    assert view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    assert not writes


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_recent_view_is_optional_and_refreshes_provisional_bars(console, width):
    from playwright.sync_api import expect

    page, reads, _, writes = setup_page(console, width)
    theme = "dark" if width == 390 else "light"
    page.add_init_script(f"localStorage.setItem('fx.theme', '{theme}')")
    data = reads[DATA]
    data["tracking"] = {"running": True, "oanda": "normal",
                        "symbols": {s: {"enabled": True, "can_update": True, "state": "watching"} for s in SYMBOLS}}
    data["live_collection"] = {"by_symbol": {s: {"enabled": True} for s in SYMBOLS}}
    data["market_feed"]["routes"][1] = {"symbol": "XAUUSD", "state": "unknown"}
    data["coverage"]["EURUSD"] = {"state": "lagging", "lag_minutes": 13}
    urls = []
    page.on("request", lambda r: urls.append(r.url))
    bars = [{"time": 1704067200 + i * 60, "open": 1.1, "high": 1.1003, "low": 1.0998, "close": 1.1002,
             "source": "oanda", "provisional": False} for i in range(120)]
    bars[-1].update(source="windows-office", provisional=True)
    reads[DATA + "/recent"] = {"symbol": "EURUSD", "digits": 5, "bars": bars, "partial": False}
    view = visit(page)
    expect(view.locator("article").last).to_contain_text("實時待確認")
    expect(view.locator("article").first).to_contain_text("落後 13 分鐘")
    assert not any("/data/recent" in url for url in urls)
    page.evaluate("""() => {
        const create = FX.candleChart, flags = FX.barFlags;
        FX.candleChart = (...args) => (window.preview = create(...args));
        FX.barFlags = (...args) => {
            const draw = flags(...args);
            return bars => { window.marked = bars.map(b => b.time); draw(bars); };
        };
    }""")
    button = view.get_by_role("button", name="查看 EURUSD 近期行情")
    button.focus()
    button.press("Enter")
    modal = page.get_by_role("dialog", name="EURUSD 近期行情")
    expect(modal).to_contain_text("辦公室工作站 暫報")
    expect(modal.locator("canvas").first).to_be_visible()
    opts = page.evaluate("preview.candles.options()")
    assert [opts["upColor"], opts["downColor"]] == ["#ffffff", "#000000"]
    assert opts["borderVisible"] and opts["wickVisible"]
    edge = "#000000" if theme == "light" else "#d9dadd"
    assert all(opts[k] == edge for k in ("wickUpColor", "wickDownColor", "borderUpColor", "borderDownColor"))
    assert page.evaluate("marked") == [bars[-1]["time"]]
    assert page.evaluate("preview.candles.data().every(b => !b.color && !b.wickColor)")
    assert modal.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    assert modal.bounding_box()["width"] <= width
    bars[-1].update(source="oanda", provisional=False, close=1.1001)
    page.clock.fast_forward(61000)
    expect(modal).to_contain_text("僅顯示正式報價")
    expect(modal.locator(".history-price")).to_contain_text("OANDA")
    expect(modal.locator(".history-price")).to_contain_text("收 1.10010")
    assert page.evaluate("marked") == []
    page.keyboard.press("Escape")
    expect(modal).to_have_count(0)
    expect(view.locator("article").first).to_contain_text("落後 13 分鐘")
    assert not writes
