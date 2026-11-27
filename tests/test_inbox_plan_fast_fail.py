"""2026-11-22：Claude 5 小時上限訊息未被識別為額度用盡，計劃連燒 18 條；快速連續失敗須自動暫停計劃。"""
import threading

import pytest

from fx.inbox.plan import PlanError, PlanManager


def _item(i, status, secs):
    return {"key": f"k{i}", "status": status, "started": f"2026-11-22T16:4{i}:00+00:00",
            "finished": f"2026-11-22T16:4{i}:{secs:02d}+00:00", "note": "出錯：AI 運行出錯"}


def _run(items):
    p = {"state": "running", "items": items}
    PlanManager._fast_fail_guard(PlanManager.__new__(PlanManager), p)
    return p


def test_three_fast_failures_pause_plan():
    p = _run([_item(1, "done", 50), _item(2, "failed", 2), _item(3, "failed", 3), _item(4, "failed", 2)])
    assert p["state"] == "paused" and "自動暫停" in p["note"]


def test_slow_failure_or_success_in_tail_keeps_running():
    assert _run([_item(1, "failed", 2), _item(2, "failed", 2), _item(3, "done", 5)])["state"] == "running"
    slow = _item(3, "failed", 0); slow["finished"] = "2026-11-22T16:55:00+00:00"
    assert _run([_item(1, "failed", 2), _item(2, "failed", 2), slow])["state"] == "running"
    assert _run([_item(1, "failed", 2), _item(2, "failed", 2)])["state"] == "running"


@pytest.mark.parametrize(("action", "state"), [("pause", "running"), ("resume", "paused"), ("cancel", "running")])
def test_stale_expected_plan_id_never_controls_replacement(action, state):
    manager = PlanManager.__new__(PlanManager)
    manager._lock = threading.RLock()
    replacement = {"id": "replacement-plan", "state": state, "items": [], "settings": {}}
    manager.data = {"active": replacement, "history": []}

    with pytest.raises(PlanError) as exc:
        getattr(manager, action)(expected_id="old-plan")

    assert exc.value.status == 409
    assert manager.data["active"] is replacement
    assert replacement["state"] == state
