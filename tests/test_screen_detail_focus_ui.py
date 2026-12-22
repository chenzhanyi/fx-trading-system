"""策略篩選詳情。僅使用離線 HTTP 回覆，不執行真實研究作業。"""
import pytest

from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401


BASE = "/api/screen/alpha"
JOB = BASE + "/job"
TUNING = BASE + "/tuning"
BATCH = "/api/optimize/alpha/eeeeeeeeeeee"
RUN = "abc123def456"
IDENTITY = dict(version=3, sheet_sha256="a"*64, code_sha256="b"*64)


def arrange(reads):
    reads[BASE] = {"code": "alpha", "name": "SMC 五步法", "symbol": "EURUSD", "timeframe": "M1",
                   "freeze": {"status": "frozen", "label": "已凍結 v3", "version": 3}, "record_state": "none"}
    reads[TUNING] = {**IDENTITY, "code": "alpha", "state": "done", "label": "已選參送篩",
                     "worker": "local", "selected_params": {"london_end": 270}}
    reads[JOB] = {"code": "alpha", "id": RUN, "version": 3, "eligible": True, "worker": "windows-mt4",
                  "state": "error", "failure_kind": "worker_timeout", "record_state": "none",
                  "timings": {"total": 718, "remote_upload": 285}, "finished": "2026-12-10T11:07:56Z",
                  "recovery": {"kind": "retry", "job_id": RUN, "worker": "auto"},
                  "formal_tuning": {"state": "done"}, "message": "RuntimeError: 工作站未回傳有效回測結果（返回碼 255）",
                  "workers": [{"id": "auto", "state": "auto", "label": "自動選擇"},
                              {"id": "local", "state": "local", "label": "本機", "enabled": True, "available": True},
                              {"id": "windows-mt4", "state": "ready", "label": "DESKTOP-01", "enabled": True,
                               "available": True}],
                  "diagnostic": ".cache/screen-diagnostics/" + RUN + ".txt"}


@pytest.mark.parametrize("width", [320, 390, 1360])
def test_retry_uses_same_job_version_and_selected_device_only_after_confirmation(console, width):
    from playwright.sync_api import expect
    page, reads, replies, writes = console
    arrange(reads)
    reads["/api/status"] = {"screen": {"running": 1, "queued": 2}}
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(ORIGIN + "/#/screen/alpha")
    expect(page.locator("main h2")).to_have_text("SMC 五步法")
    expect(page.locator(".screen-conclusion:visible")).to_have_text("篩選中斷，可重試")
    expect(page.locator(".screen-reason:visible")).to_contain_text("家用工作站連線逾時")
    expect(page.locator(".screen-tip")).to_contain_text("目前已可接單")
    expect(page.locator(".screen-tuning-record summary")).to_contain_text("調優已完成")
    visible = page.locator("main").inner_text()
    for detail in ("RuntimeError", ".cache/", "返回碼", "上傳", "耗時", "london_end", "已選參送篩", "DESKTOP-01"):
        assert detail not in visible
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator("#lamps").evaluate("el => el.scrollWidth <= el.clientWidth")
    page.locator(".screen-diagnostics summary").first.click()
    expect(page.locator(".screen-diagnostics")).to_contain_text("耗時")
    page.locator(".screen-tuning-record summary").first.click()
    assert "london_end" in page.locator("main").inner_text()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    select = page.get_by_label("執行工作站", exact=True)
    assert select.input_value() == "auto"
    select.select_option("local")
    btn = page.get_by_role("button", name="重試篩選 v3")
    page.once("dialog", lambda dialog: dialog.dismiss())
    btn.click()
    assert writes == []
    replies[JOB] = {"state": "queued"}
    reads[JOB] = {**reads[JOB], "state": "queued", "id": "1234567890ab", "eligible": False,
                  "recovery": None, "message": "", "worker": None, "worker_requested": "local"}
    page.once("dialog", lambda dialog: dialog.accept())
    btn.click()
    expect(page.locator(".screen-job-indicator")).to_contain_text("排隊中")
    assert writes == [(JOB, {"version": 3, "worker": "local", "retry_of": RUN})]
    expect(btn).to_have_count(0)


@pytest.mark.parametrize("mode", ["unconfirmed", "review", "stale", "auto", "old_id", "done", "skipped"])
def test_unknown_failure_and_interlocks(console, mode):
    from playwright.sync_api import expect
    page, reads, _, writes = console
    arrange(reads)
    if mode == "unconfirmed":
        reads[JOB].pop("failure_kind")
    if mode == "review":
        reads[JOB]["recovery"] = {"kind": "review", "reason": "尚未確認遠端程序是否已經停止。"}
    if mode == "stale":
        reads[BASE]["freeze"]["version"] = 4
    if mode == "auto":
        reads[JOB]["auto_retry_pending"] = True
    if mode == "old_id":
        reads[JOB]["recovery"]["job_id"] = "111111111111"
    if mode in ("done", "skipped"):
        reads[JOB].update(state=mode, recovery=None)
    page.goto(ORIGIN + "/#/screen/alpha")
    panel = page.locator(".screen-outcome")
    expect(panel).to_be_visible()
    if mode == "unconfirmed":
        expect(panel).to_contain_text("原因待確認")
        assert "逾時" not in panel.inner_text()
    else:
        expect(panel.locator('[data-focus-key="screen-detail-run"]')).to_have_count(0)
        assert "可重試" not in panel.inner_text()
    assert writes == []


@pytest.mark.parametrize("wrong_version", [False, True])
def test_grid_recovery_shows_only_pinned_batch_in_an_explicit_fold(console, wrong_version):
    from playwright.sync_api import expect
    page, reads, _, writes = console
    arrange(reads)
    reads[JOB] = {"code": "alpha", "version": 3, "state": "idle", "eligible": False,
                  "formal_tuning": {"state": "grid"}, "reasons": ["先完成調優"]}
    grid = dict(id="eeeeeeeeeeee", status="paused", memory=True, client_ref="tb-aaaa0000aaaa-alpha-grid")
    reads[TUNING] = {**IDENTITY, "code": "alpha", "label": "首輪網格調優", "state": "grid",
                     "grid_progress": grid, "worker": "windows-mt4", "message": "失敗 1 組"}
    reads[BATCH] = {**grid, **IDENTITY, "basis": "screen", "strategy": "alpha", "cases": [],
                    "can_retry_memory": True, "start": "2015-01-01", "end": "2021-01-01"}
    if wrong_version:
        reads[BATCH]["code_sha256"] = "c"*64
    page.goto(ORIGIN + "/#/screen/alpha?view=tuning")
    expect(page.locator(".screen-conclusion:visible")).to_have_text("凍結 v3 · 正式調優暫停")
    expect(page.locator(".screen-reason")).to_contain_text("工作站記憶體不足")
    expect(page.locator(".optimize-panel")).to_have_count(0)
    page.locator(".screen-tuning-batch summary").click()
    retry = page.get_by_role("button", name="資源恢復後重試")
    if wrong_version:
        expect(page.locator(".optimize-panel")).to_contain_text("與本版調優紀錄不符")
        expect(retry).to_have_count(0)
    else:
        expect(retry).to_be_visible()
        page.once("dialog", lambda dialog: dialog.dismiss())
        retry.click()
    assert writes == []


@pytest.mark.parametrize(("width", "status"), [(320, "paused"), (390, "done"), (1360, "failed")])
def test_changed_market_disables_both_grid_retries_and_pauses_waiting_candidates(console, width, status):
    from playwright.sync_api import expect
    page, reads, _, writes = console
    arrange(reads)
    page.set_viewport_size({"width": width, "height": 844})
    phase = "grid" if status == "paused" else "error"
    blocked = "調參行情已更新，原批次無法接續。需使用同一份行情重新調優整批。"
    grid = {"id": "eeeeeeeeeeee", "client_ref": "tb-aaaa0000aaaa-alpha-grid",
            "status": status, "memory": False, "retry_blocked_reason": blocked}
    cases = [{"id": "01", "status": "failed", "error_kind": "out_of_memory"}]
    if status == "paused":
        cases.append({"id": "02", "status": "queued"})
    reads[JOB] = {"code": "alpha", "version": 3, "state": "idle", "eligible": False,
                  "formal_tuning": {"state": phase}, "reasons": ["先完成調優"]}
    reads[TUNING] = {**IDENTITY, "code": "alpha", "label": "首輪網格調優", "state": phase, "failed": 1,
                     "grid_progress": grid, "message": blocked}
    reads[BATCH] = {**grid, **IDENTITY, "basis": "screen", "strategy": "alpha", "cases": cases,
                    "can_retry_memory": True, "message": "工作站記憶體不足，資源恢復後可重試。"}
    page.goto(ORIGIN + "/#/screen/alpha?view=tuning")
    expect(page.locator(".screen-reason:visible")).to_contain_text("調參行情已更新")
    fold = page.locator(".screen-tuning-batch")
    fold.locator("summary").click()
    expect(fold.get_by_text(blocked, exact=True)).to_be_visible()
    for name in ("資源恢復後重試", "重試失敗的候選"):
        expect(fold.get_by_role("button", name=name)).to_have_count(0)
    if status == "paused":
        expect(fold.get_by_text("隨批次暫停", exact=True)).to_be_visible()
        expect(fold.get_by_text("排隊中", exact=True)).to_have_count(0)
    assert "資源恢復後可重試" not in fold.inner_text()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if status == "failed":
        # A matching original batch alone doesn't prove the previous remote process stopped.
        del reads[TUNING]["grid_progress"]["retry_blocked_reason"]
        del reads[BATCH]["retry_blocked_reason"]
        reads[BATCH]["can_retry_memory"] = False
        reads[TUNING]["message"] = "工作站記憶體不足"
        for allowed in (None, False):
            if allowed is not None:
                reads[BATCH]["can_retry_failed"] = allowed
            page.reload()
            fold.locator("summary").click()
            expect(fold.locator(".optimize-batch-card")).to_be_visible()
            expect(fold.get_by_role("button", name="重試失敗的候選")).to_have_count(0)
        reads[BATCH]["can_retry_failed"] = True
        page.reload()
        fold.locator("summary").click()
        page.once("dialog", lambda dialog: dialog.dismiss())
        fold.get_by_role("button", name="重試失敗的候選").click()
    assert writes == []


@pytest.mark.parametrize("width", [320, 1360])
def test_cost_attribution_explains_the_loss_and_keeps_amounts_in_diagnostics(console, width):
    from playwright.sync_api import expect
    page, reads, _, writes = console
    arrange(reads)
    page.set_viewport_size({"width": width, "height": 844})
    reads[JOB].update(record_state="current", eligible=False, recovery=None)
    reads[BASE].update(record_state="current", record={"version": 3, "ruleset_id": "two_round_v2",
        "stopped_at": "1", "passed": False, "gates": {"1": {"status": "fail", "n_trades": 30,
            "threshold_trades": 20}}, "ranges": {"tune": ["2015-01-01", "2021-01-01"]},
        "baseline_costs": {"net_pips": -0.4, "gross_pips": 0.7, "cost_pips": 1.1,
                           "cost_state": "verified", "cost_effect": "offset"}})
    page.goto(ORIGIN + "/#/screen/alpha")
    expect(page.locator(".screen-outcome")).to_contain_text("扣除交易成本後已無盈利")
    assert "毛期望" not in page.locator("main").inner_text()
    page.locator(".screen-diagnostics summary").first.click()
    expect(page.locator(".screen-diagnostics")).to_contain_text("毛期望 0.7000")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not writes


def test_record_supersedes_previous_failed_attempt_chart_waits_for_expansion(console):
    from playwright.sync_api import expect
    page, reads, _, writes = console
    arrange(reads)
    reads[JOB].update(record_state="current", eligible=False, recovery=None)
    reads[BASE].update(record_state="current", record={"version": 3, "ruleset_id": "two_round_v2",
        "stopped_at": "A1", "passed": False, "gates": {"A1": {"status": "fail", "n_trades": 9,
            "threshold_trades": 30}}, "ranges": {"tune": ["2015-01-01", "2021-01-01"]}})
    reads[BASE + "/chart"] = {"code": "alpha", "available": False, "reason": "尚無可用圖表"}
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    page.goto(ORIGIN + "/#/screen/alpha")
    expect(page.locator(".screen-outcome")).to_contain_text("成交樣本不足")
    assert not any(url.endswith(("/chart", "/screen/jobs")) for url in requests)
    assert "逾時" not in page.locator("main").inner_text()
    page.locator(".screen-chart-fold summary").click()
    expect(page.locator(".screen-history")).to_contain_text("尚無可用圖表")
    assert writes == []
