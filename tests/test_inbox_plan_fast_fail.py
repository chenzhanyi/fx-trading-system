"""Single-strategy dispatch failures and operator controls on conversion plans."""
import threading

import pytest

from fx.inbox.plan import PlanError, PlanManager
from fx.inbox.store import Store, code_for
from test_inbox_ingest import _flow


@pytest.mark.parametrize("fault", ["preflight", "source", "import", "enqueue"])
def test_rejected_item_frees_window_for_next_and_stays_failed_after_reload(tmp_path, monkeypatch, fault):
    flow = _flow(tmp_path)
    store = Store(flow.root / "_收件庫.json")
    keys = ["doc-0123456789:I01", "doc-0123456789:I02"]
    bad_code, good_code = map(code_for, keys)
    path = tmp_path / "plan.json"
    first_read = True

    def source(key):
        nonlocal first_read
        if key == keys[0] and fault in ("preflight", "source"):
            if fault == "preflight" or not first_read:
                raise ValueError("來源已損壞")
            first_read = False
        return {"text": "快線上穿慢線做多。", "symbol": "EURUSD", "fingerprint": key}

    if fault == "import":
        original = flow.import_items
        def fail_import(items):
            if items[0]["code"] == bad_code:
                raise OSError("無法建立策略檔案")
            return original(items)
        monkeypatch.setattr(flow, "import_items", fail_import)
    if fault == "enqueue":
        original = flow._enqueue
        def fail_enqueue(directory, *args, **kwargs):
            if directory.name == bad_code:
                raise OSError("無法寫入這筆任務的狀態")
            return original(directory, *args, **kwargs)
        monkeypatch.setattr(flow, "_enqueue", fail_enqueue)

    manager = PlanManager(flow, store, path, source, start_thread=False)
    manager.create(keys, {"parallel": 1, "window_limit": 1})
    manager = PlanManager(flow, store, path, source, start_thread=False)
    manager.tick()
    plan = manager.status()["plan"]
    bad, good = plan["items"]
    assert plan["state"] == "running" and plan["counts"] == {"failed": 1, "running": 1}
    assert bad["note"] and bad["finished"] and bad["started"] is None
    assert good["code"] == good_code and flow.list()["queue"]["queued"] == [good_code]
    assert manager.data["active"]["starts"] == [good["started"]]


def test_unreadable_plan_returns_its_terminal_receipt(tmp_path):
    flow = _flow(tmp_path)
    def missing(key):
        raise KeyError(key)
    manager = PlanManager(flow, Store(flow.root / "_收件庫.json"), tmp_path / "plan.json", missing, start_thread=False)
    receipt = manager.create(["doc-0123456789:I01"], {})["plan"]
    assert receipt["state"] == "done" and receipt["counts"] == {"failed": 1}
    assert manager.status()["last"]["id"] == receipt["id"] and manager.status()["plan"] is None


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
