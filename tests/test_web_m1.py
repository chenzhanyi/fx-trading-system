"""策略單次回測與舊結果重跑必須沿用規則單的 M1，所有任務只寫入暫存目錄。"""
import json
import threading

import pytest

from fx.strategies.ma_cross import MACross
from fx.web import jobs
from fx.web.server import make_server
from test_genflow_service_ui import chromium  # noqa: F401
from test_web import FakeRunner, SEGMENTS, _req, _wait


CODE = "minute_sample"
FORM = dict(strategy=CODE, symbol="XAUUSD", tf="M1", start="2015-01-01", end="2021-01-01",
            cost="data", slippage=0, sizing="risk", risk=1, balance=10000, params={})


@pytest.fixture
def site(tmp_path):
    directory = tmp_path / "strategies" / CODE
    directory.mkdir(parents=True)
    (directory / "規則單.md").write_text(
        "# 分鐘策略\n\n## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n"
        "| 名稱 | 分鐘策略 |\n| 版本 | 1 |\n| 品種 | XAUUSD |\n| 判定週期 | M1 |\n", encoding="utf-8")
    (directory / "strategy.py").write_text(
        "from fx.strategies.ma_cross import MACross as Strategy\nDEFAULTS = Strategy().params\n")
    runs = tmp_path / "runs"
    source = runs / "old-minute"
    source.mkdir(parents=True)
    params = dict(strategy_key=CODE, symbol="XAUUSD", timeframe="M1", start=FORM["start"], end=FORM["end"],
                  cost_model="data", slippage_pips=0, sizing="risk", risk_pct=1, initial_balance=10000,
                  strategy_params={}, holdout=False)
    (source / "params.json").write_text(json.dumps(params))
    for name in ("trades", "orders", "rejects"):
        (source / f"{name}.json").write_text("[]")
    (source / "summary.json").write_text("{}")
    server = make_server(0, runs_dir=runs, data_dir=tmp_path / "data", segments=SEGMENTS,
                         strategies_dir=directory.parent, registry={CODE: MACross, "ma_cross": MACross},
                         runner=FakeRunner(runs))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.jobs.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_m1_one_off_and_confirmed_rerun(site):
    def post(path="/api/jobs", **body):
        status, raw = _req(site, "POST", path, json.dumps({**FORM, **body}),
                           {"Content-Type": "application/json", "X-FX-Token": site.token})
        return status, json.loads(raw)

    meta = json.loads(_req(site, "GET", "/api/meta")[1])
    assert meta["rerun_timeframes"] == jobs.OPTIMIZE_TFS
    assert meta["rerun_timeframes"].count("M1") == 1
    builtin = json.loads(_req(site, "GET", "/api/strategies/ma_cross")[1])
    assert builtin["rerun_timeframes"] == ["M5", "M15", "H1", "H4", "D1"]
    for override in ({"tf": "M5"}, {"tf": "W1"}, {"strategy": "ma_cross"},
                     {"end": "2021-01-02"}, {"end": "2024-01-02"}):
        assert post(**override)[0] == 400
    assert post("/api/jobs/preview", base_run="old-minute", tf="M5")[0] == 400
    assert not site.jobs.list()
    status, job = post()
    assert status == 202
    assert _wait(site.jobs, job["id"])["status"] == "done"
    status, preview = post("/api/jobs/preview", base_run="old-minute")
    assert status == 200 and preview["request"]["tf"] == "M1"
    status, job = post(base_run="old-minute", preview_fingerprint=preview["fingerprint"])
    assert status == 202
    assert _wait(site.jobs, job["id"])["status"] == "done"
    assert [argv[argv.index("--tf") + 1] for argv, _ in site.jobs.runner.calls] == ["M1", "M1"]


@pytest.mark.parametrize("width", [390, 1280])
def test_browser_posts_m1_from_strategy_and_run(site, chromium, width):
    page = chromium.new_page(viewport={"width": width, "height": 844})
    origin = f"http://127.0.0.1:{site.server_port}"
    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/")
               else route.abort())
    page.set_default_timeout(10000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        for url, label, submit, endpoint in [
            (f"strategies/{CODE}", "跑一次回測", "開始回測", "/api/jobs"),
            ("run/old-minute", "改參數重跑", "檢視重跑差異", "/api/jobs/preview"),
        ]:
            page.goto(f"{origin}/#/{url}")
            page.get_by_text(label, exact=True).first.click()
            form = page.locator("form.rerun")
            tf = form.get_by_label("判定週期")
            assert tf.input_value() == "M1" and tf.is_disabled()
            assert tf.locator("option").all_text_contents() == ["M1"]
            with page.expect_response(lambda r: r.url == origin + endpoint and r.request.method == "POST") as result:
                form.get_by_role("button", name=submit).click()
            assert result.value.ok and result.value.request.post_data_json["tf"] == "M1"
        assert not errors
    finally:
        page.close()


def test_changed_sheet_never_silently_replaces_old_m1_with_m5(site, chromium):
    sheet = site.app.strategies_dir / CODE / "規則單.md"
    sheet.write_text(sheet.read_text(encoding="utf-8").replace("| M1 |", "| M5 |"), encoding="utf-8")
    origin = f"http://127.0.0.1:{site.server_port}"
    page = chromium.new_page()
    page.set_default_timeout(10000)
    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/")
               else route.abort())
    try:
        page.goto(f"{origin}/#/run/old-minute")
        page.get_by_text("改參數重跑", exact=True).first.click()
        tf = page.locator("form.rerun").get_by_label("判定週期")
        assert tf.input_value() == "" and not tf.evaluate("el => el.checkValidity()")
        assert "M1" not in tf.locator("option").all_text_contents()
        tf.select_option("M5")
        assert tf.evaluate("el => el.checkValidity()")
    finally:
        page.close()
