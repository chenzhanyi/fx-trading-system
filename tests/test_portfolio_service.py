"""Portfolio service, its independent Web client, and the existing CLI on temporary state."""
import argparse
import json
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from fx.data import config as data_config
from fx.risk import cli, service


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    # An explicitly separate local shadow root never asks for official pause receipts or live inputs.
    shadow = root / "test-shadow"
    shadow.mkdir()
    monkeypatch.setenv("FX_SHADOW_DIR", str(shadow))
    settings = {"risk_account": {"enabled": True, "database": "risk/accounts.sqlite3"},
                "shadow": {"directory": "unused-shadow"}}
    monkeypatch.setattr(data_config, "ROOT", root)
    monkeypatch.setattr(data_config, "settings", lambda: settings)
    return root, settings


def wait_for(check):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.01)
    pytest.fail("timed out waiting for portfolio service")


@contextmanager
def running(project, *, interval=60):
    root, settings = project
    client = service.PortfolioClient(settings, root)
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(service.run, settings, root, stop, interval=interval, poll=0.01)
        try:
            def published():
                if worker.done():
                    worker.result()
                return client.snapshot["revision"] is not None
            wait_for(published)
            yield client
        finally:
            stop.set()
            worker.result(timeout=5)


def risk_cli(*argv):
    parser = argparse.ArgumentParser()
    cli.add_args(parser)
    args = parser.parse_args(argv)
    args.func(args)


def event_count(project, kind):
    root, _ = project
    uri = (root / "risk/accounts.sqlite3").as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        return db.execute("SELECT COUNT(*) FROM account_events WHERE kind=?", (kind,)).fetchone()[0]


def test_service_owns_observation_and_controls_across_console_and_service_restarts(project):
    root, settings = project
    offline = service.PortfolioClient(settings, root)
    assert offline.snapshot["revision"] is None and "停止" in offline.snapshot["error"]
    with pytest.raises(service.PortfolioUnavailable):
        offline.change("allow", 0)
    assert not (root / "risk").exists()

    with running(project, interval=0.10) as client:
        assert client.snapshot["mode"] == "allow"
        # A second managed process must exit without advancing the account.
        already_stopped = threading.Event()
        already_stopped.set()
        with pytest.raises(ValueError, match="已有監測服務"):
            service.run(settings, root, already_stopped)
        assert client.change("reduce_only", 0)["revision"] == 1
        replacement_console = service.PortfolioClient(settings, root)
        assert replacement_console.snapshot["mode"] == "reduce_only"
        with pytest.raises(ValueError, match="已更新"):
            replacement_console.change("halted", 0)
        risk_cli("status", "--advance")
        risk_cli("halt")
        wait_for(lambda: replacement_console.snapshot.get("halted") is True)
        assert event_count(project, "manual_mode") == 1
        assert event_count(project, "source_observation") >= 2

    assert client.snapshot["mode"] is None and "停止" in client.snapshot["error"]
    with running(project) as restarted:
        assert (restarted.snapshot["mode"], restarted.snapshot["revision"]) == ("reduce_only", 1)
        assert restarted.change("halted", 1)["revision"] == 2


def test_control_collision_and_uncertain_delivery_never_repeat(project, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = service.PortfolioMonitor.change

    def slow_change(self, mode, revision):
        entered.set()
        assert release.wait(5)
        return original(self, mode, revision)

    monkeypatch.setattr(service.PortfolioMonitor, "change", slow_change)
    with running(project) as client, ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(service, "COMMAND_SECONDS", 0.25)
        pending = executor.submit(client.change, "halted", 0)
        try:
            assert entered.wait(2)
            with pytest.raises(ValueError, match="另一個護欄操作"):
                client.change("reduce_only", 0)
            with pytest.raises(service.PortfolioUnavailable, match="重新查看"):
                pending.result(timeout=2)
        finally:
            release.set()
        wait_for(lambda: client.snapshot["revision"] == 1)
        assert client.snapshot["mode"] == "halted"
        assert event_count(project, "manual_mode") == 1


def test_stale_expired_abandoned_and_previous_owner_commands(project):
    root, settings = project
    with running(project) as client:
        directory = client.directory
        status = json.loads((directory / "status.json").read_text())
        old_owner = status["owner"]
        status["updated_at"] -= service.STALE_SECONDS + 10
        service.atomic_write_json(directory / "status.json", status)
        assert client.snapshot["mode"] is None and "過期" in client.snapshot["error"]
        with pytest.raises(service.PortfolioUnavailable, match="過期"):
            client.change("halted", 0)

        def request(identity, owner, expires):
            value = {"id": identity, "owner": owner, "mode": "halted", "revision": 0, "expires": expires}
            service.atomic_write_json(directory / "request.json", value)
        expired = uuid.uuid4().hex
        with service._lease(directory / "control.lock", expired):
            request(expired, old_owner, time.monotonic() - 1)
            time.sleep(0.06)
        request(uuid.uuid4().hex, old_owner, time.monotonic() + 60)
        time.sleep(0.06)  # requester's lock has already disappeared
        assert event_count(project, "manual_mode") == 0

    # A crash could leave a perfectly fresh publication and request on disk, but no valid owner.
    status["updated_at"] = time.time()
    service.atomic_write_json(directory / "status.json", status)
    assert service.PortfolioClient(settings, root).snapshot["mode"] is None
    stale = uuid.uuid4().hex
    with service._lease(directory / "control.lock", stale):
        request(stale, old_owner, time.monotonic() + 60)
        with running(project, interval=0.05) as replacement:
            before = event_count(project, "source_observation")
            wait_for(lambda: event_count(project, "source_observation") > before)
            assert replacement.snapshot["mode"] == "allow"
            assert event_count(project, "manual_mode") == 0


def test_guard_preserves_restrictions_while_observation_is_failing(project, monkeypatch):
    from fx.risk.account import Account

    fail = threading.Event()
    original = Account.advance

    def advance(self, *args, **kwargs):
        if fail.is_set():
            raise OSError("測試巡檢失敗")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Account, "advance", advance)
    with running(project, interval=0.03) as client:
        fail.set()
        wait_for(lambda: client.snapshot["error"] == "測試巡檢失敗")
        assert client.change("reduce_only", 0)["error"] == "測試巡檢失敗"
        with pytest.raises(ValueError, match="只可收緊"):
            client.change("allow", 1)
        fail.clear()
        wait_for(lambda: client.snapshot["error"] is None)
        assert client.change("allow", 1)["revision"] == 2


def test_monitor_command_uses_production_entry_and_disabled_account_stays_read_only(project, monkeypatch):
    root, settings = project
    called = []
    monkeypatch.setattr(service, "serve", lambda got, base: called.append((got, base)))
    risk_cli("monitor")
    assert called == [(settings, root)]
    settings["risk_account"]["enabled"] = False
    risk_cli("monitor")
    service.run(settings, root, threading.Event())
    client = service.PortfolioClient(settings, root)
    assert not client.snapshot["enabled"] and client.snapshot["error"] is None
    assert called == [(settings, root)]
    assert not (root / "risk").exists()
    settings["risk_account"]["enabled"] = "incorrect"
    invalid = service.PortfolioClient(settings, root)
    assert invalid.config_error and not invalid.snapshot["enabled"]


def test_console_guard_forwards_once_and_refuses_stale_or_offline_changes(project):
    from types import SimpleNamespace
    from fx.web.api import ApiError
    from fx.web.server import Handler

    handler = Handler.__new__(Handler)
    handler._check_token = lambda: None
    request = {"mode": "reduce_only", "revision": 0}
    handler._read_json = lambda limit: request
    path = "/api/operations/shadow-guard"
    with running(project) as client:
        handler.server = SimpleNamespace(app=object(), jobs=None, console=object(), portfolio_monitor=client)
        assert handler._api("GET", path, {})[1]["revision"] == 0
        status, updated = handler._api("POST", path, {})
        assert status == 200 and updated["mode"] == "reduce_only" and updated["revision"] == 1
        with pytest.raises(ApiError) as stale:
            handler._api("POST", path, {})
        assert stale.value.status == 409
    request.update(mode="halted", revision=1)
    with pytest.raises(ApiError) as offline:
        handler._api("POST", path, {})
    assert offline.value.status == 503
    assert handler._api("GET", path, {})[1]["revision"] is None
    assert event_count(project, "manual_mode") == 1
