import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from fx.web.api import App, run_availability, run_detail
from fx.web.server import Handler
from fx.genflow.flow import Flow


def _app(tmp_path):
    runs, data, strategies = (tmp_path / name for name in ("runs", "data", "strategies"))
    runs.mkdir(); data.mkdir(); strategies.mkdir()
    return App(runs, data, {"tune": ("2020-01-01", "2021-01-01"),
                            "validate": ("2021-01-01", "2022-01-01"),
                            "holdout": ("2022-01-01", None)}, {}, {}, strategies_dir=strategies)


def test_run_availability_checks_primary_detail_metadata_and_missing_reason(tmp_path):
    app = _app(tmp_path)
    run = app.runs_dir / "run-ok"
    run.mkdir()
    (run / "params.json").write_text(json.dumps({"strategy": "Demo", "symbol": "EURUSD", "timeframe": "H1"}))
    (run / "summary.json").write_text(json.dumps({"n_trades": 7, "net_pnl_usd": 12.5}))
    (run / "trades.json").write_text("[]")
    assert run_detail(app, "run-ok")[0] == 200
    assert run_availability(app, "run-ok") == (True, None)
    available, reason = run_availability(app, "run-absent")
    assert available is False and "已刪除或不可用" in reason

    (run / "summary.json").write_text("{")
    available, reason = run_availability(app, "run-ok")
    assert available is False and "格式" in reason


def test_run_availability_matches_detail_for_legacy_bad_dates_and_unreadable_trades(tmp_path):
    app = _app(tmp_path)
    run = app.runs_dir / "legacy"
    run.mkdir()
    (run / "params.json").write_text(json.dumps({
        "strategy": "Demo", "symbol": "EURUSD", "timeframe": "H1",
        "start": "not-a-date", "end": "2020-03-01",
    }))
    (run / "summary.json").write_text(json.dumps({"n_trades": 1}))
    (run / "trades.json").write_text("[]")
    with pytest.raises(ValueError):
        run_detail(app, "legacy")
    available, reason = run_availability(app, "legacy")
    assert available is False and "格式" in reason

    # With valid dates and no optional summary/trades files, detail succeeds.
    (run / "params.json").write_text(json.dumps({
        "strategy": "Demo", "symbol": "EURUSD", "timeframe": "H1",
        "start": "2020-02-01", "end": "2020-03-01",
    }))
    (run / "summary.json").unlink()
    (run / "trades.json").unlink()
    assert run_detail(app, "legacy")[0] == 200
    assert run_availability(app, "legacy") == (True, None)

    trades = run / "trades.json"
    trades.write_text("[]")
    assert run_detail(app, "legacy")[0] == 200
    assert run_availability(app, "legacy") == (True, None)  # warm availability cache
    old_mtime = trades.stat().st_mtime_ns
    trades.write_bytes(b"\xff ")  # same size, with the prior mtime restored
    os.utime(trades, ns=(old_mtime, old_mtime))
    with pytest.raises(UnicodeDecodeError):
        run_detail(app, "legacy")
    available, reason = run_availability(app, "legacy")
    assert available is False and "格式" in reason


def test_frontend_gates_links_and_checks_primary_run_first():
    root = Path(__file__).parents[1] / "src/fx/web/static/js"
    optimize = (root / "optimize.js").read_text()
    inbox = (root / "inbox.js").read_text()
    run = (root / "run.js").read_text()
    assert "r.run_available" in optimize and "run_missing_reason" in optimize
    assert "available === true" in inbox and "flow_missing_reason" in inbox
    primary = run.index("const runPath = \"/api/runs/\"")
    components = run.index('FX.get(runPath + "/trades")')
    assert primary < components


def test_inbox_current_and_history_flow_availability_uses_flow_code_dir(tmp_path):
    strategy_root = tmp_path / "strategies"
    strategy_root.mkdir()
    good = strategy_root / "good"
    good.mkdir()
    (good / "流程狀態.json").write_text('{"state":"frozen"}', encoding="utf-8")
    invalid = strategy_root / "invalid"
    invalid.mkdir()
    (invalid / "流程狀態.json").write_text("{", encoding="utf-8")
    linked = strategy_root / "linked"
    linked.mkdir()
    external = tmp_path / "outside.json"
    external.write_text('{"state":"frozen"}', encoding="utf-8")
    (linked / "流程狀態.json").symlink_to(external)

    flow = SimpleNamespace(root=strategy_root)
    flow.code_dir = lambda code: Flow.code_dir(flow, code)
    inbox = SimpleNamespace(
        flow=flow,
        list=lambda: {"ideas": [
            {"code": "good", "conversion": {"outcome": "done"}},
            {"code": "invalid", "conversion": {"outcome": "failed"}},
            {"code": "linked", "conversion": {"outcome": "done"}},
            {"code": None},
        ]},
        detail=lambda _key: {"code": "good", "name": "Good"},
        repairs=SimpleNamespace(snapshot=lambda: {"revision": 0, "last": None, "running": 0, "queued": 0}),
        plan=SimpleNamespace(status=lambda: {"plan": {"items": [
            {"code": "good"}, {"code": "invalid"}, {"code": "linked"},
        ]}, "last": {"items": [{"code": "gone"}]}}),
    )
    fake = SimpleNamespace(server=SimpleNamespace(inbox=inbox, gen=flow),
                           _attach_plan_pause_reason=lambda _status: None)
    status, payload = Handler._inbox(fake, "GET", "/api/inbox", {})
    assert status == 200
    ideas = {row["code"]: row for row in payload["ideas"]}
    assert ideas["good"]["flow_available"] is True
    assert "flow_available" not in ideas["good"]["conversion"]
    assert ideas["invalid"]["flow_available"] is False and "格式" in ideas["invalid"]["flow_missing_reason"]
    assert ideas["linked"]["flow_available"] is False
    assert payload["ideas"][3]["flow_available"] is False

    status, payload = Handler._inbox(fake, "GET", "/api/inbox/plan", {})
    assert status == 200
    assert payload["plan"]["items"][0]["flow_available"] is True
    assert payload["plan"]["items"][1]["flow_available"] is False
    assert payload["plan"]["items"][2]["flow_available"] is False
    assert payload["last"]["items"][0]["flow_available"] is False

    status, payload = Handler._inbox(fake, "GET", "/api/inbox/idea", {"key": "idea-key"})
    assert status == 200 and payload["flow_available"] is True


def test_optimizer_batch_api_keeps_metrics_and_marks_deleted_run(tmp_path):
    app = _app(tmp_path)
    case = {"run_id": "gone", "summary": {"net_pnl_usd": 42, "n_trades": 3}}
    optimizer = SimpleNamespace(get=lambda _code, _batch: {"cases": [case]})
    fake = SimpleNamespace(server=SimpleNamespace(app=app, jobs=None, optimizer=optimizer),
                           _is_risk=lambda _path: False, _is_projection=lambda _path: False)
    status, payload = Handler._api(fake, "GET", "/api/optimize/demo/0123456789ab", {})
    assert status == 200
    result = payload["cases"][0]
    assert result["run_available"] is False
    assert "已刪除或不可用" in result["run_missing_reason"]
    assert result["summary"] == {"net_pnl_usd": 42, "n_trades": 3}


def test_missing_run_page_makes_one_request_and_shows_one_error(tmp_path):
    import shutil
    import subprocess
    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node")
    from test_console import DOM_SHIM

    static = Path(__file__).parents[1] / "src/fx/web/static/js"
    script = DOM_SHIM + "document.getElementById = () => null; document.title = ''; globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' });\n" + (static / "common.js").read_text(encoding="utf-8") + (static / "run.js").read_text(encoding="utf-8") + r"""
const calls = [], errors = [];
FX.get = async (path) => { calls.push(path); throw new Error("找不到這次回測"); };
FX.errorBox = (message) => { errors.push(message); return FX.h("p", null, message); };
const main = FX.h("main");
FX.views.run(main, "gone", new URLSearchParams());
setTimeout(() => {
  console.log(JSON.stringify({ calls, errors }));
}, 0);
""";
    js = tmp_path / "missing_run.js"
    js.write_text(script, encoding="utf-8")
    result = subprocess.run([node, str(js)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout.strip().splitlines()[-1])
    assert output["calls"] == ["/api/runs/gone"]
    assert output["errors"] == ["找不到這次回測"]
