from __future__ import annotations

import threading

import pytest

from fx.operations.admission import AdmissionClosed, AdmissionGate


def test_admission_gate_closes_rejects_new_work_and_requires_matching_owner(tmp_path):
    gate = AdmissionGate(tmp_path)
    with gate.work_lease("test:dispatch"):
        assert gate.status()["active_count"] == 1
    assert gate.status()["active_count"] == 0
    token = "owner-token-1234567890"
    assert gate.close(token, timeout=0)["drained"]
    assert gate.status()["closed"]
    with pytest.raises(AdmissionClosed):
        with gate.work_lease("test:late-start"):
            pass
    with pytest.raises(RuntimeError, match="does not own"):
        gate.release("other-token-1234567890")
    assert gate.status()["closed"]
    assert gate.release(token)["released"]
    with gate.work_lease("test:resumed"):
        pass


def test_quiesce_waits_for_existing_work_lease_and_stays_closed_on_timeout(tmp_path):
    gate = AdmissionGate(tmp_path)
    entered, finish = threading.Event(), threading.Event()

    def writer():
        with gate.work_lease("ledger-writer"):
            entered.set()
            finish.wait(5)

    thread = threading.Thread(target=writer)
    thread.start()
    assert entered.wait(2)
    with pytest.raises(RuntimeError, match="still draining"):
        gate.close("owner-token-1234567890", timeout=0)
    assert gate.status()["closed"] and gate.status()["active_count"] == 1
    finish.set()
    thread.join(2)
    assert not thread.is_alive()
    assert gate.close("owner-token-1234567890", timeout=0)["drained"]
    assert gate.release("owner-token-1234567890")["released"]


def test_matching_rollback_token_can_reopen_after_drain_timeout(tmp_path):
    gate = AdmissionGate(tmp_path)
    entered, finish = threading.Event(), threading.Event()

    def writer():
        with gate.work_lease("safe-current-transaction"):
            entered.set()
            finish.wait(5)

    thread = threading.Thread(target=writer)
    thread.start()
    assert entered.wait(2)
    with pytest.raises(RuntimeError, match="still draining"):
        gate.close("manager-token-1234567890", timeout=0)
    # Manager stop failed: only the matching token rolls back admission. The
    # extant lease is allowed to finish normally and is never interrupted.
    result = gate.release("manager-token-1234567890")
    assert result["released"] and result["active_count"] == 1
    with gate.work_lease("after-rollback"):
        pass
    finish.set()
    thread.join(2)
    assert not thread.is_alive()


def test_quiesce_token_is_recoverable_after_restart_but_hidden_from_status(tmp_path):
    gate = AdmissionGate(tmp_path)
    token = "manager-recovery-token-12345"
    gate.close(token, timeout=0)
    recovered = AdmissionGate(tmp_path)
    assert recovered.owner_token() == token
    assert "token" not in recovered.status()
    assert recovered.release(token)["released"]
