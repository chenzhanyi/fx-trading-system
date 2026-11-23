"""Pure-contract checks for the strategy-screen history chart renderer."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCREEN_JS = Path(__file__).parents[1] / "src/fx/web/static/js/screen.js"
NODE = shutil.which("node")


def _run(tmp_path: Path, data: dict, code: str = "sample") -> dict:
    script = f"""
globalThis.window = {{ FX: {{ h() {{ return {{}}; }}, views: {{}} }} }};
{SCREEN_JS.read_text(encoding='utf-8')}
const result = window.FX.screenHistoryChart.validate({json.dumps(data, ensure_ascii=False)}, {json.dumps(code)});
console.log(JSON.stringify(result));
"""
    path = tmp_path / "screen_chart.js"
    path.write_text(script, encoding="utf-8")
    run = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _run_frontend_helpers(tmp_path: Path, expression: str) -> object:
    script = f"""
globalThis.window = {{ FX: {{ h() {{ return {{}}; }}, views: {{}},
  num: (v) => String(v), pips: (v) => `${{v}} 點`, rangeText: (a,b) => `${{a}}→${{b}}`, pct: String }} }};
{SCREEN_JS.read_text(encoding='utf-8')}
console.log(JSON.stringify({expression}));
"""
    path = tmp_path / "screen_chart_helpers.js"
    path.write_text(script, encoding="utf-8")
    run = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _chart(classification: str = "A", period_id: str = "development") -> dict:
    label = "開發段" if period_id == "development" else "調參段"
    period = {"id": period_id, "label": label, "start": "2015-01-01T00:00:00Z", "end_exclusive": "2024-01-01T00:00:00Z"}
    return {
        "code": "sample", "classification": classification, "available": True, "source": "stored", "period": period,
        "boundary": ({"time": "2021-01-01T00:00:00Z", "label": "全系統調參／驗證分界（A 仍以九年整段計）"}
                     if classification == "A" else
                     {"time": period["end_exclusive"], "label": "調參／驗證分界" if classification == "B" else "調參段末"}),
        "trades": [{"entry_time": "2015-01-02T01:00:00Z", "exit_time": "2015-01-02T02:00:00Z", "direction": "long",
                    "lots": 0.1, "pnl_pips": 2.0, "pnl_usd": 20.0, "n_partials": 0, "exit_reason": "止盈"}],
        "equity": [{"time": "2015-01-02T02:00:00Z", "equity_usd": 10020.0}],
        "drawdown": [{"time": "2015-01-02T02:00:00Z", "drawdown_usd": 0.0, "drawdown_pct": 0.0}],
        "pips": [{"time": "2015-01-02T02:00:00Z", "cum_pips": 2.0, "drawdown_pips": 0.0}],
        "monthly": [{"period": "2015-01", "pnl_usd": 20.0, "trades": 1}],
        "yearly": [{"period": "2015", "pnl_usd": 20.0, "trades": 1}],
        "summary": {"initial_balance": 10000.0, "final_balance": 10020.0, "total_pnl_usd": 20.0,
                    "max_drawdown_usd": 0.0, "max_drawdown_pct": 0.0, "n_trades": 1},
        "gates": [{"id": "A1" if classification == "A" else "1", "status": "fail", "period": period,
                   "metrics": {"n_trades": 1, "threshold": 30, "lower_bound": -0.5}, "reason": "下界未達門檻"}],
        "warnings": ["僅顯示已使用的開發／調參區間；不含保留段。"],
    }


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_valid_history_payload_accepts_failed_results_in_only_class_period(tmp_path):
    a = _run(tmp_path, _chart("A", "development"))
    assert a == {"ok": True, "available": True, "period": _chart()["period"], "boundary": _chart()["boundary"],
                 "warnings": ["僅顯示已使用的開發／調參區間；不含保留段。"]}
    bdata = _chart("B", "tune")
    bdata["gates"] = [{**bdata["gates"][0], "id": "4"}]
    b = _run(tmp_path, bdata)
    assert b["ok"] and b["available"] and b["period"]["id"] == "tune"


@pytest.mark.skipif(NODE is None, reason="沒有 node")
@pytest.mark.parametrize("mutate", [
    lambda d: d.update(classification="B"),
    lambda d: d["trades"][0].update(exit_time="2024-01-01T00:00:00Z"),
    lambda d: d["monthly"].append({"period": "2024-01", "pnl_usd": 5, "trades": 1}),
    lambda d: d.update(holdout_summary={"n_trades": 3}),
    lambda d: d["gates"][0].update(period={**d["period"], "id": "validate", "label": "驗證段"}),
])
def test_history_payload_fails_closed_on_wrong_period_or_holdout_data(tmp_path, mutate):
    data = _chart()
    mutate(data)
    result = _run(tmp_path, data)
    assert not result["ok"]
    assert "停止顯示" in result["reason"]


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_history_payload_rejects_range_after_2024_cutoff(tmp_path):
    data = _chart()
    data["period"]["end_exclusive"] = "2024-01-02T00:00:00Z"
    result = _run(tmp_path, data)
    assert not result["ok"] and "2024 前截止" in result["reason"]


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_history_payload_requires_class_specific_recorded_boundary(tmp_path):
    data = _chart()
    data["boundary"]["time"] = data["period"]["end_exclusive"]
    result = _run(tmp_path, data)
    assert not result["ok"] and "分界" in result["reason"]


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_replayed_history_requires_exact_recomputation_warning(tmp_path):
    data = _chart()
    data["source"] = "replayed"
    result = _run(tmp_path, data)
    assert not result["ok"] and "警語" in result["reason"]
    data["warnings"].append("未保存逐筆結果；依相同凍結與設定重新計算。")
    assert _run(tmp_path, data)["ok"]


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_unavailable_history_keeps_exact_safety_warning(tmp_path):
    warning = "無法確認凍結版本與實際計算完全一致，圖表不可用。"
    data = {"code": "sample", "available": False, "warnings": [warning], "reason": "版本已變"}
    result = _run(tmp_path, data)
    assert result == {"ok": True, "available": False, "warnings": [warning], "reason": "版本已變"}


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_detail_warning_and_period_boundary_marker_are_exact(tmp_path):
    script = f"""
globalThis.window = {{ FX: {{ h() {{ return {{}}; }}, views: {{}} }} }};
{SCREEN_JS.read_text(encoding='utf-8')}
console.log(JSON.stringify(window.FX.screenHistoryChart.SCREEN_INTENT_WARNING));
"""
    path = tmp_path / "screen_warning.js"
    path.write_text(script, encoding="utf-8")
    run = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == "圖示用於理解結果；修改策略須升版本並計入家族與多重比較，不得為通過門檻調參。"
    source = SCREEN_JS.read_text(encoding="utf-8")
    assert '"調參／驗證分界"' in source
    assert '"全系統調參／驗證分界（A 仍以九年整段計）"' in source
    assert "timeToCoordinate(boundarySecond)" in source


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_gate_reason_uses_only_recorded_trade_and_lower_bound_thresholds(tmp_path):
    result = _run_frontend_helpers(tmp_path, "window.FX.screenHistoryChart.gateReason({id:'A1',status:'fail',reason:'hidden',metrics:{n_trades:18,threshold_trades:30,bootstrap:{lower_bound:-0.5},threshold_lower_bound:0}})")
    assert "已記錄狀態：不通過" in result
    assert "成交 18 筆（門檻至少 30 筆）" in result
    assert "採用下界 -0.5 點（門檻大於 0 點）" in result


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_recorded_range_display_excludes_other_ranges_and_unexecuted_v2_fields(tmp_path):
    result = _run_frontend_helpers(tmp_path, "window.FX.screenHistoryChart.recordedRangeText({lineage:{classification:'B'},ranges:{tune:['tune-start','tune-end'],validate:['held-start','held-end'],holdout:['held-start','held-end']}},true)")
    assert result == "tune tune-start→tune-end"
    result = _run_frontend_helpers(tmp_path, "window.FX.screenHistoryChart.recordedRangeText({lineage:{classification:'A'},ranges:{development:['dev-start','dev-end'],tune:['tune-start','tune-end'],validate:['held-start','held-end']}},true)")
    assert result == "development dev-start→dev-end"


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_revision2_class_a_tuning_period_chart_is_accepted(tmp_path):
    """Rules revision 2 (11-23): A1-A4 judged on the tuning segment only, boundary at its end."""
    data = _chart("A", "tune")
    data["period"]["end_exclusive"] = "2021-01-01T00:00:00Z"
    data["gates"][0]["period"] = data["period"]
    data["boundary"] = {"time": "2021-01-01T00:00:00Z", "label": "調參／驗證分界"}
    result = _run(tmp_path, data)
    assert result["ok"] and result["available"] and result["period"]["id"] == "tune"
    nine_year_label = {**data, "boundary": {"time": "2021-01-01T00:00:00Z",
                                            "label": "全系統調參／驗證分界（A 仍以九年整段計）"}}
    assert not _run(tmp_path, nine_year_label)["ok"]
    text = _run_frontend_helpers(tmp_path, "window.FX.screenHistoryChart.recordedRangeText({lineage:{classification:'A'},ranges:{tune:['tune-start','tune-end'],validate:['val-start','val-end']}},true)")
    assert text == "tune tune-start→tune-end"
