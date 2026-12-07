"""選單列快照：網關／lane／下單 EA 的問題要抬高那一行與整體等級；狀態檔過時要判停更。"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from fx.operations import manager_snapshot as ms


def _iso(secs_ago=0):
    return (datetime.now(timezone.utc) - timedelta(seconds=secs_ago)).isoformat()


def _gw(tmp_path, monkeypatch, status, row_id="order-gateway"):
    monkeypatch.setenv("FX_LIVE_GATEWAY_DIR", str(tmp_path))
    base = {"updated_at": _iso(1), "mode": "live", "send_enabled": False}
    (tmp_path / "status.json").write_text(json.dumps({**base, **status}), encoding="utf-8")
    row = {"id": row_id, "name": row_id, "state": "ready"}
    ms._enrich_order(row)
    return row


def _level(row):
    snap = ms.localize_snapshot({"services": [row]})
    return snap["services"][0]["status_level"], snap["overall_level"]


def test_healthy_gateway_stays_normal(tmp_path, monkeypatch):
    row = _gw(tmp_path, monkeypatch, {})
    assert _level(row)[0] == "normal"


@pytest.mark.parametrize("status,expected", [
    ({"risk": {"halted": {"drawdown_pct": 7}}}, "failure"),
    ({"strategies": {"s1": {"frozen": "對賬不一致"}}}, "failure"),
    ({"stopless": [1]}, "failure"),
    ({"send_enabled": True, "ea": {"last_book_at": _iso(600)}}, "failure"),
    ({"halt": {"reason": "手動"}}, "attention"),
    ({"risk": {"daily_locked": True}}, "attention"),
    ({"strategies": {"s1": {"breaker": {"consecutive": {"losses": 3}}}}}, "attention"),
    ({"ready": {"ready": False, "note": "重啟後未就緒"}, "ea": {"last_book_at": _iso(1)}}, "attention"),
    ({"close_all": {"in_progress": ["s1"]}}, "attention"),
    ({"close_all": {"last": {"id": 1, "dry": True, "at": _iso(5)}, "in_progress": []},
      "halt": {"reason": "全部平倉：x", "source": "close_all", "at": _iso(4)}}, "attention"),
])
def test_gateway_problems_drive_level(tmp_path, monkeypatch, status, expected):
    row = _gw(tmp_path, monkeypatch, status)
    assert _level(row) == (expected, expected)


def test_gateway_stale_status_is_failure(tmp_path, monkeypatch):
    row = _gw(tmp_path, monkeypatch, {"updated_at": _iso(200)})
    assert "網關巡檢停更" in row["error_summary"]
    assert _level(row) == ("failure", "failure")


def test_gateway_stale_threshold_reads_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(ms, "system_settings", lambda: {"live_gateway": {"cycle_s": 100}})
    row = _gw(tmp_path, monkeypatch, {"updated_at": _iso(200)})
    assert _level(row)[0] == "normal"


def test_dry_close_all_notice_only_for_that_halt(tmp_path, monkeypatch):
    last = {"id": 1, "dry": True, "at": _iso(60)}
    later_manual = {"reason": "手動", "source": "halt", "at": _iso(10)}
    row = _gw(tmp_path, monkeypatch, {"close_all": {"last": last, "in_progress": []}, "halt": later_manual})
    assert "只記下將平的票據" not in json.dumps(row, ensure_ascii=False)
    assert "人工全停" in row["error_summary"]


def test_mt4_order_demo_age_computed_from_last_book(tmp_path, monkeypatch):
    (tmp_path / "mt4order.json").write_text(json.dumps({"last_keepalive_ok_at": _iso(1)}), encoding="utf-8")
    row = _gw(tmp_path, monkeypatch, {"ea": {"last_book_at": _iso(600), "age_s": 1, "terminal": {"connected": True}}},
              row_id="mt4-order-demo")
    assert "沒有回報" in row["error_summary"]
    assert _level(row) == ("failure", "failure")


def _lane(tmp_path, monkeypatch, wall_ago, pipe_state=None):
    monkeypatch.setenv("FX_FXNEXT_LIVE_DIR", str(tmp_path))
    (tmp_path / "lane.json").write_text(json.dumps({"wall_clock": _iso(wall_ago), "pipelines": ["p1"]}), encoding="utf-8")
    (tmp_path / "p1").mkdir(exist_ok=True)
    (tmp_path / "p1" / "status.json").write_text(json.dumps({"state": pipe_state or "ok", "reason": "r"}), encoding="utf-8")
    row = {"id": "fxnext-live", "name": "fxnext", "state": "ready"}
    ms._enrich_fxnext(row)
    return row


def test_fxnext_levels(tmp_path, monkeypatch):
    assert _level(_lane(tmp_path, monkeypatch, 5))[0] == "normal"
    assert _level(_lane(tmp_path, monkeypatch, 5, "error")) == ("failure", "failure")
    assert _level(_lane(tmp_path, monkeypatch, 5, "gap")) == ("attention", "attention")
    row = _lane(tmp_path, monkeypatch, 3600)
    assert "停更" in row["error_summary"] and _level(row) == ("failure", "failure")


def test_stale_pull_failure_is_attention(monkeypatch):
    old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
    new = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    snap = ms.localize_snapshot({"services": [], "pull": {"state": "failed", "finished_at_utc": old, "error_summary": "x"}})
    assert snap["manager_digest"]["pull"]["level"] == "attention"
    assert "已過時" in snap["manager_digest"]["pull"]["detail"]
    snap = ms.localize_snapshot({"services": [], "pull": {"state": "failed", "finished_at_utc": new, "error_summary": "x"}})
    assert snap["manager_digest"]["pull"]["level"] == "failure"


def test_contract_check_alert_is_attention(tmp_path, monkeypatch):
    bad = {"msg": "合約大小核對未過：XAUUSD 不符；真倉策略停新增風險（紙上照常）", "strategy": None}
    row = _gw(tmp_path, monkeypatch, {"alerts": [bad]})
    assert _level(row) == ("attention", "attention") and "合約大小核對未過" in row["error_summary"]
    ok = {"msg": "合約大小核對已通過：真倉策略恢復按風控新增風險", "strategy": None}
    assert _level(_gw(tmp_path, monkeypatch, {"alerts": [ok, bad]}))[0] == "normal"


@pytest.mark.parametrize("reason,expected", [
    ("派工/來源完整性尚未核實", "attention"),   # 刻意停等人工核對，不是故障
    ("帳本被外部寫入", "failure"),
])
def test_halted_batch_review_hold_is_attention_not_failure(reason, expected):
    row = {"id": "main:005", "kind": "main", "namespace": "main", "batch_number": 5,
           "state": "halted", "error_summary": reason, "version": "v"}
    snap = ms.localize_snapshot({"services": [], "batches": {"batches": [row]}})
    assert snap["batches"]["batches"][0]["status_level"] == expected
    assert snap["overall_level"] == expected


def test_old_partial_pull_is_labelled_as_outdated():
    pull = {"state": "completed_with_errors", "finished_at_utc": _iso(5 * 86400),
            "steps": [{"id": "fxcm_demo02", "outcome": "partial", "finished_at_utc": _iso(5 * 86400),
                       "error_summary": "來源無報價 193 分鐘"}]}
    snap = ms.localize_snapshot({"services": [], "pull": pull})
    assert snap["overall_level"] == "attention"
    assert "上次拉取已過時（120 小時前）" in (snap["manager_digest"]["detail"] or "")
