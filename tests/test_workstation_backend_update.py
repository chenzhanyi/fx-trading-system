"""控制台「部署」按鈕：已裝桌面客戶端的工作站改走原地「只更新後端」，結果回報在 deployment 欄位。"""
import subprocess
import time
from types import SimpleNamespace

import pytest

from fx.shadow import workstations as ws


class _Host(SimpleNamespace):
    __hash__ = object.__hash__


def _host(i="windows-office"):
    return _Host(id=i, host="100.0.0.1", enabled=True, research_enabled=True)


def _wait(w, hid):
    end = time.time() + 5
    while time.time() < end and w._deployments[hid]["state"] == "installing":
        time.sleep(0.02)
    return w._deployments[hid]


@pytest.mark.parametrize("rc,state", [(0, "installed"), (1, "failed")])
def test_client_host_runs_backend_update(monkeypatch, rc, state):
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(returncode=rc, stdout=b"", stderr=b"Backend COT readiness check failed (exit 0)")
    monkeypatch.setattr(subprocess, "run", fake_run)
    w, h = ws.Workstations(), _host()
    w._entries[h] = ({"client": True}, 0, False)
    w.install(h, {})
    row = _wait(w, h.id)
    assert calls and calls[0][-2:] == ["update-backend", "windows-office"]
    assert row["state"] == state and row["mode"] == "update-backend" and row.get("finished_at")
    if rc:
        assert "readiness" in row["error"]
    assert h not in w._entries                     # 更新後重新探測


def test_second_update_refused_while_one_runs(monkeypatch):
    w, h = ws.Workstations(), _host()
    w._deployments["windows-mt4"] = {"state": "installing"}
    with pytest.raises(ValueError):
        w.install(h, {})


def test_update_available_flag_follows_incompatible(monkeypatch):
    w, h = ws.Workstations(), _host()
    w._entries[h] = ({"state": "incompatible"}, float("inf"), False)
    rows = w.list({h.id: h})
    assert rows[0]["update_available"] is True
