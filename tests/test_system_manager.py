import importlib.util
import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import textwrap
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("system_manager", Path(__file__).parents[1] / "scripts/system_manager.py")
sm = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sm)


@pytest.fixture(autouse=True)
def isolate_manager_host(monkeypatch):
    """Default host probes to deterministic offline values; individual probe tests override them."""
    from fx.operations import lifecycle

    class Result:
        returncode = 1
        stdout = ""
        stderr = ""

    monkeypatch.setattr(sm, "_launchctl", lambda *args, **kwargs: Result())
    monkeypatch.setattr(sm, "_tailscale_state", lambda: None)
    monkeypatch.setattr(lifecycle, "session_identity", lambda: {"boot_uuid": "fixture-boot", "asid": "fixture-session"})
    monkeypatch.setattr("fx.bridge.bindaddr.resolve_bind", lambda configured: (configured, None))
    monkeypatch.setattr(sm.urllib.request, "urlopen", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("network probe disabled in tests")))

    class SocketProbe:
        def __getattr__(self, name):
            return getattr(socket, name)

        @staticmethod
        def create_connection(*args, **kwargs):
            raise OSError("host probe disabled in unit tests")

    monkeypatch.setattr(sm, "socket", SocketProbe())


def test_label_is_unique_to_checkout(tmp_path):
    assert sm.label_for("bridge", tmp_path) != sm.label_for("bridge", tmp_path / "other")
    assert sm.label_for("relay-office", tmp_path).endswith("relay_office")


def test_default_services_exclude_mac_order_services():
    specs = sm.service_specs()
    assert set(specs) == set(sm.IDS)
    assert specs["fxnext-live"][1][-4:] == ["fx", "live", "fxnext", "run"]
    assert "order-gateway" not in specs
    assert "mt4-order-demo" not in specs                       # 倉庫預設 attached：不納管
    assert specs["console"][1][-2:] == ["fx", "serve"]
    assert specs["bridge"][1][-2:] == ["fx", "bridge"]
    assert specs["shadow"][1][-3:] == ["fx", "shadow", "run"]
    assert specs["cot-poll"][1][-3:] == ["poll-daemon", "--interval-seconds", "900"]
    assert specs["cot-sync"][1][-4:] == ["--host", "windows-mt4", "--interval-seconds", "900"]


def test_console_management_url_and_probe_share_configured_port(monkeypatch):
    monkeypatch.setattr(sm.config, "settings", lambda: {"console": {"port": 18765}, "bridge": {"port": 8790}})
    monkeypatch.setattr(sm, "_relay_commands", lambda settings: {})
    specs = sm.service_specs()
    assert specs["console"][2] == 18765
    assert specs["console"][1][-2:] == ["fx", "serve"]
    assert sm._api_base() == "http://127.0.0.1:18765"


def test_overview_json_carries_configured_panel_url(monkeypatch, capsys):
    from fx.operations import lifecycle, manager_snapshot
    monkeypatch.setattr(sm.config, "settings", lambda: {"console": {"port": 18765}})
    monkeypatch.setattr(sm, "_http_api", lambda *args, **kwargs: {"ok": True, "services": []})
    monkeypatch.setattr(lifecycle, "observe", lambda result: None)
    monkeypatch.setattr(sm, "_manager_busy", lambda root: {"state": "idle"})
    monkeypatch.setattr(manager_snapshot, "present_snapshot", lambda result, root: result)
    assert sm.main(["--json", "overview"]) == 0
    assert json.loads(capsys.readouterr().out)["panel_url"] == "http://127.0.0.1:18765"


def test_overview_json_keeps_configured_panel_url_when_console_offline(monkeypatch, capsys):
    from fx.operations import manager_snapshot
    monkeypatch.setattr(sm.config, "settings", lambda: {"console": {"port": 18765}})
    monkeypatch.setattr(sm, "_http_api", lambda *args, **kwargs: (_ for _ in ()).throw(sm.ConsoleUnavailable("offline fixture")))
    monkeypatch.setattr(sm, "manage", lambda *args, **kwargs: {"ok": True, "batches": {"batches": []}, "services": []})
    monkeypatch.setattr(sm, "_filter_offline_batches", lambda listing, **kwargs: listing)
    monkeypatch.setattr(sm, "_manager_busy", lambda root: {"state": "idle"})
    monkeypatch.setattr(manager_snapshot, "present_snapshot", lambda result, root: result)
    assert sm.main(["--json", "overview"]) == 0
    assert json.loads(capsys.readouterr().out)["panel_url"] == "http://127.0.0.1:18765"


def test_serve_defaults_to_configured_port_and_keeps_explicit_guard(monkeypatch):
    from fx import cli
    from fx.web import server
    seen = []
    monkeypatch.setattr(cli.config, "settings", lambda: {"console": {"port": 18765}})
    monkeypatch.setattr(server, "serve", seen.append)
    cli.cmd_serve(type("Args", (), {"port": None})())
    assert seen == [18765]
    with pytest.raises(SystemExit, match="8770"):
        cli.cmd_serve(type("Args", (), {"port": 8770})())


def test_dependency_reports_mapping_without_secrets(monkeypatch):
    monkeypatch.setattr(sm.socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    result = sm._deps()
    assert result[0]["state"] == "unavailable"
    assert result[0]["id"] == "office-ssh"
    assert "100.86.44.110:22" in result[0]["detail"]
    assert "UU 9090" in result[0]["detail"]
    assert "token" not in result[0]["detail"].lower()


def test_dependency_probes_configured_office_ssh_endpoint(monkeypatch):
    calls = []
    visited = []
    class Connected:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
    def connect(address, timeout):
        calls.append((address, timeout))
        return Connected()
    monkeypatch.setattr(sm.socket, "create_connection", connect)
    result = sm._deps()
    assert calls == [(('100.86.44.110', 22), 3)]
    assert result[0]["state"] == "available"
    assert "SSH 認證" in result[0]["detail"]


def test_dependency_probe_retries_once_before_reporting_office_down(monkeypatch):
    calls = []
    class Connected:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
    def flaky(address, timeout):
        calls.append(address)
        if len(calls) == 1:
            raise OSError("timed out")
        return Connected()
    monkeypatch.setattr(sm.socket, "create_connection", flaky)
    assert sm._deps()[0]["state"] == "available"
    assert len(calls) == 2


def test_start_order_and_stop_order_contract():
    assert sm.START_ORDER == ("bridge", "relay-demo", "relay-office", "edge-pull-office", "cot-poll", "cot-sync",
                              "genflow", "research", "shadow", "portfolio-risk", "fxnext-live", "console")
    assert sm.START_ORDER.index("edge-pull-office") > sm.START_ORDER.index("bridge")      # 轉送本機接收端 ⟹ 排在 bridge 之後
    assert sm.STOP_ORDER.index("edge-pull-office") < sm.STOP_ORDER.index("bridge")        # 先停回傳再停接收端
    assert not set(sm.MAC_ORDER_SERVICES).intersection(sm.STOP_ORDER + sm.IDS)
    assert sm.STOP_ORDER[0] == "shadow" and sm.STOP_ORDER[-1] == "console"
    assert sm.STOP_ORDER.index("genflow") < sm.STOP_ORDER.index("console")


def test_restart_does_not_start_after_stop_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(sm, "service_specs", lambda root: {"bridge": ("bridge", [], 8790)})
    monkeypatch.setattr(sm, "_stop_one", lambda *a: (False, "still running"))
    calls = []
    monkeypatch.setattr(sm, "_start_one", lambda *a: calls.append(a) or (True, "started"))
    out = sm.manage("restart", "bridge", tmp_path)
    assert not out["ok"] and calls == []


def test_action_lock_does_not_block_status(monkeypatch, tmp_path):
    directory = sm.manager_dir(tmp_path)
    directory.mkdir(parents=True)
    with (directory / "manager.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(sm, "service_specs", lambda root: {"bridge": ("bridge", [], 8790)})
        monkeypatch.setattr(sm, "_describe", lambda *a: {"id": "bridge", "name": "bridge", "state": "stopped", "detail": "", "pid": None})
        status = sm.manage("status", "bridge", tmp_path)
        assert status["busy"]["state"] == "running"
        assert status["busy"]["description"] == "管理器正在執行操作"
        assert status["ok"]
        fcntl.flock(held, fcntl.LOCK_UN)
        idle = sm.manage("status", "bridge", tmp_path)
        assert idle["ok"] and idle["busy"]["state"] == "idle"


def test_status_reports_announced_manager_lock_owner(tmp_path, monkeypatch):
    directory = sm.manager_dir(tmp_path)
    directory.mkdir(parents=True)
    path = directory / "manager.lock"
    with path.open("w+") as held:
        inode = path.stat().st_ino
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sm._write_manager_operation(held, "stop", ["all"])
        assert path.stat().st_ino == inode
        assert path.read_text() == ""
        assert (directory / "manager-operation.json").exists()
        monkeypatch.setattr(sm, "service_specs", lambda root: {"bridge": ("bridge", [], 8790)})
        monkeypatch.setattr(sm, "_describe", lambda *a: {"id": "bridge", "name": "bridge", "state": "stopped", "detail": "", "pid": None})
        busy = sm.manage("status", "bridge", tmp_path)["busy"]
        assert busy["state"] == "running"
        assert busy["action"] == "stop" and busy["services"] == ["all"]
        assert "停止整套服務" in busy["description"]
        contender = sm.manage("start", "bridge", tmp_path)
        assert not contender["ok"] and contender["busy"]["state"] == "running"
        assert contender["busy"]["action"] == "stop"


def test_status_treats_dead_manager_sidecar_as_unannounced_busy(tmp_path, monkeypatch):
    directory = sm.manager_dir(tmp_path)
    directory.mkdir(parents=True)
    path = directory / "manager.lock"
    with path.open("w+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (directory / "manager-operation.json").write_text(json.dumps({
            "action": "stop", "services": ["all"], "target": "all", "pid": 2147483647,
        }))
        monkeypatch.setattr(sm, "service_specs", lambda root: {"bridge": ("bridge", [], 8790)})
        monkeypatch.setattr(sm, "_describe", lambda *a: {"id": "bridge", "name": "bridge",
            "state": "stopped", "detail": "", "pid": None})
        busy = sm.manage("status", "bridge", tmp_path)["busy"]
        assert busy["state"] == "running"
        assert busy["action"] == "unknown"
        assert busy["description"] == "管理器正在執行操作"


def test_status_ignores_unlocked_stale_manager_receipt(tmp_path, monkeypatch):
    directory = sm.manager_dir(tmp_path)
    directory.mkdir(parents=True)
    path = directory / "manager.lock"
    path.write_text('{"action":"stop","services":["all"]}')
    monkeypatch.setattr(sm, "service_specs", lambda root: {"bridge": ("bridge", [], 8790)})
    monkeypatch.setattr(sm, "_describe", lambda *a: {"id": "bridge", "name": "bridge", "state": "stopped", "detail": "", "pid": None})
    assert sm.manage("status", "bridge", tmp_path)["busy"]["state"] == "idle"


def test_stop_reports_failed_persistent_disable_when_service_is_unloaded(monkeypatch):
    class Failed:
        returncode = 5
        stdout = ""
        stderr = "launchd denied"
    monkeypatch.setattr(sm, "_pid", lambda *args: None)
    monkeypatch.setattr(sm, "_loaded", lambda *args: False)
    monkeypatch.setattr(sm, "_describe", lambda *args: {"state": "stopped", "detail": "未運行"})
    monkeypatch.setattr(sm, "_launchctl", lambda *args, **kwargs: Failed())
    ok, detail = sm._stop_one("console", {"console": ("console", [], 8801)})
    assert not ok
    assert "目前無程序" in detail and "持久停用失敗" in detail and "launchd denied" in detail


@pytest.mark.parametrize("error", [OSError("launchctl unavailable"), subprocess.TimeoutExpired("launchctl", 1)])
def test_stop_converts_disable_exceptions_to_failure(monkeypatch, error):
    monkeypatch.setattr(sm, "_pid", lambda *args: None)
    monkeypatch.setattr(sm, "_loaded", lambda *args: False)
    monkeypatch.setattr(sm, "_describe", lambda *args: {"state": "stopped", "detail": "未運行"})
    monkeypatch.setattr(sm, "_launchctl", lambda *args, **kwargs: (_ for _ in ()).throw(error))
    ok, detail = sm._stop_one("console", {"console": ("console", [], 8801)})
    assert not ok and "持久停用失敗" in detail


def test_stop_converts_bootout_exception_to_service_failure(monkeypatch):
    class Disabled:
        returncode = 0
        stdout = stderr = ""
    def launchctl(command, *_args, **_kwargs):
        if command == "disable": return Disabled()
        raise OSError("launchctl unavailable")
    monkeypatch.setattr(sm, "_pid", lambda *args: 4321)
    monkeypatch.setattr(sm, "_loaded", lambda *args: True)
    monkeypatch.setattr(sm, "_launchctl", launchctl)
    ok, detail = sm._stop_one("console", {"console": ("console", [], 8801)})
    assert not ok and "無法停止服務" in detail and "launchctl bootout 無法執行" in detail


def test_all_stop_failure_does_not_write_clean_receipt(monkeypatch, tmp_path):
    from fx.operations import lifecycle

    specs = {service: (service, [], None) for service in sm.IDS}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs)
    monkeypatch.setattr(sm, "_pid", lambda *args: None)
    monkeypatch.setattr(sm, "_loaded", lambda *args: False)
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service,
        "state": "stopped", "detail": "offline", "pid": None})
    monkeypatch.setattr(sm, "_close_local_quiescence", lambda *args: None)
    monkeypatch.setattr(sm, "_remote_pending", lambda *args: [])
    class FailedDisable:
        returncode = 5
        stdout = ""
        stderr = "disable denied"
    monkeypatch.setattr(sm, "_launchctl", lambda *args, **kwargs: FailedDisable())
    clean = []
    monkeypatch.setattr(lifecycle, "mark_clean", lambda *args: clean.append(args))
    result = sm.manage("stop", "all", tmp_path)
    assert not result["ok"] and "停止失敗" in result["message"]
    assert result["failures"] == [{"service": sm.STOP_ORDER[0],
                                    "message": "目前無程序，但持久停用失敗：disable denied"}]
    assert clean == []


def test_single_stop_surfaces_persistent_disable_result(monkeypatch, tmp_path):
    monkeypatch.setattr(sm, "service_specs", lambda root: {"bridge": ("bridge", [], 8790)})
    monkeypatch.setattr(sm, "_pid", lambda *args: None)
    monkeypatch.setattr(sm, "_loaded", lambda *args: False)
    monkeypatch.setattr(sm, "_describe", lambda *args: {"id": "bridge", "name": "bridge",
        "state": "stopped", "detail": "未運行", "pid": None})
    monkeypatch.setattr(sm, "_remote_pending", lambda *args: [])
    class Disabled:
        returncode = 0
        stdout = stderr = ""
    monkeypatch.setattr(sm, "_launchctl", lambda *args, **kwargs: Disabled())
    result = sm.manage("stop", "bridge", tmp_path)
    assert result["ok"] and result["message"] == "目前無程序；已持久停用"
    assert result["failures"] == []


def test_all_stop_persists_disable_for_each_unloaded_service_before_clean_receipt(monkeypatch, tmp_path):
    from fx.operations import lifecycle

    specs = {service: (service, [], None) for service in sm.IDS}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs)
    monkeypatch.setattr(sm, "_pid", lambda *args: None)
    monkeypatch.setattr(sm, "_loaded", lambda *args: False)
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service,
        "state": "stopped", "detail": "未運行", "pid": None})
    monkeypatch.setattr(sm, "_close_local_quiescence", lambda *args: None)
    monkeypatch.setattr(sm, "_remote_pending", lambda *args: [])
    disables = []
    class Disabled:
        returncode = 0
        stdout = stderr = ""
    monkeypatch.setattr(sm, "_launchctl", lambda *args, **kwargs: disables.append(args) or Disabled())
    clean = []
    monkeypatch.setattr(lifecycle, "mark_clean", lambda *args: clean.append(args))
    result = sm.manage("stop", "all", tmp_path)
    assert result["ok"] and len(disables) == len(sm.IDS)
    assert all(args[0] == "disable" for args in disables)
    assert clean


def test_stop_all_includes_config_disabled_installed_office_job(monkeypatch, tmp_path):
    from fx.operations import lifecycle

    specs = {service: (service, ["configured"], None) for service in sm.IDS if service != "relay-office"}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs.copy())
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service,
        "state": "stopped", "detail": "未運行", "pid": None})
    monkeypatch.setattr(sm, "_close_local_quiescence", lambda *args: None)
    monkeypatch.setattr(sm, "_remote_pending", lambda *args: [])
    calls = []
    visited = []
    office_state = {"pid": 4242, "loaded": True}
    def pid(service, *_):
        return office_state["pid"] if service == "relay-office" else None
    def loaded(service, *_):
        return office_state["loaded"] if service == "relay-office" else False
    monkeypatch.setattr(sm, "_pid", pid)
    monkeypatch.setattr(sm, "_loaded", loaded)
    monkeypatch.setattr(sm, "_pid_alive", lambda _pid: False)
    commands = []
    class CommandResult:
        returncode = 0
        stdout = stderr = ""
    def launchctl(*args, **kwargs):
        commands.append(args)
        if args[0] == "bootout":
            office_state.update(pid=None, loaded=False)
        return CommandResult()
    monkeypatch.setattr(sm, "_launchctl", launchctl)
    def stop(service, service_specs, root):
        visited.append((service, service_specs[service]))
        if service == "relay-office":
            return original_stop(service, service_specs, root)
        calls.append((service, specs[service]))
        return True, "已停止"
    original_stop = sm._stop_one
    monkeypatch.setattr(sm, "_stop_one", stop)
    clean = []
    monkeypatch.setattr(lifecycle, "mark_clean", lambda *args: clean.append(args))
    result = sm.manage("stop", "all", tmp_path)
    assert result["ok"]
    assert calls[-1][0] == "console"
    assert any(service == "relay-office" and value[1] == [] for service, value in visited)
    assert [args[0] for args in commands] == ["disable", "bootout"]
    assert all(args[1] == f"{sm._launch_domain()}/{sm.label_for('relay-office', tmp_path)}" for args in commands)
    assert office_state == {"pid": None, "loaded": False}
    assert clean


def test_stop_all_omitted_office_failure_prevents_clean_receipt(monkeypatch, tmp_path):
    from fx.operations import lifecycle

    specs = {service: (service, ["configured"], None) for service in sm.IDS if service != "relay-office"}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs.copy())
    monkeypatch.setattr(sm, "_pid", lambda *args: None)
    monkeypatch.setattr(sm, "_loaded", lambda service, *_: service == "relay-office")
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service,
        "state": "stopped", "detail": "未運行", "pid": None})
    monkeypatch.setattr(sm, "_close_local_quiescence", lambda *args: None)
    monkeypatch.setattr(sm, "_remote_pending", lambda *args: [])
    class Denied:
        returncode = 5
        stdout = ""
        stderr = "disable denied"
    commands = []
    def launchctl(*args, **kwargs):
        commands.append(args)
        return Denied()
    monkeypatch.setattr(sm, "_launchctl", launchctl)
    original_stop = sm._stop_one
    def stop(service, service_specs, root):
        if service == "relay-office":
            return original_stop(service, service_specs, root)
        return True, "已停止"
    monkeypatch.setattr(sm, "_stop_one", stop)
    clean = []
    monkeypatch.setattr(lifecycle, "mark_clean", lambda *args: clean.append(args))
    result = sm.manage("stop", "all", tmp_path)
    assert not result["ok"]
    assert any(item["service"] == "relay-office" for item in result["failures"])
    assert commands and commands[0][0] == "disable"
    assert not clean


@pytest.mark.parametrize("verification, expected", [("timeout", False), ("absent", True)])
def test_stop_all_unknown_office_probe_requires_confirmed_stopped_state(
        monkeypatch, tmp_path, verification, expected):
    from fx.operations import lifecycle

    specs = {service: (service, ["configured"], None) for service in sm.IDS if service != "relay-office"}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs.copy())
    office_plist = sm._launch_agents_dir(tmp_path) / f"{sm.label_for('relay-office', tmp_path)}.plist"
    assert not office_plist.exists()
    office_target = f"{sm._launch_domain()}/{sm.label_for('relay-office', tmp_path)}"
    monkeypatch.setattr(sm, "_close_local_quiescence", lambda *args: None)
    monkeypatch.setattr(sm, "_remote_pending", lambda *args: [])
    original_stop = sm._stop_one
    monkeypatch.setattr(sm, "_stop_one", lambda service, *args, **kwargs: original_stop(service, *args, **kwargs)
                        if service == "relay-office" else (True, "已停止"))
    now = [0.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(sm.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    commands = []
    clean = []
    monkeypatch.setattr(lifecycle, "mark_clean", lambda *args: clean.append(args))

    class Result:
        returncode = 0
        stdout = stderr = ""

    def launchctl(*args, **kwargs):
        commands.append(args)
        if args[0] == "print" and args[1] == office_target:
            if not any(call[0] == "bootout" for call in commands):
                raise subprocess.TimeoutExpired("launchctl print", 0.8)
            if verification == "timeout":
                raise subprocess.TimeoutExpired("launchctl print", 0.8)
            absent = Result()
            absent.returncode = 113
            absent.stderr = "Bad request.\nCould not find service \"label\" in domain for service"
            return absent
        if args[0] == "print":
            absent = Result()
            absent.returncode = 113
            absent.stderr = "Could not find service \"label\""
            return absent
        return Result()

    monkeypatch.setattr(sm, "_launchctl", launchctl)
    result = sm.manage("stop", "all", tmp_path)
    assert result["ok"] is expected
    assert [call[:2] for call in commands if len(call) > 1 and call[1] == office_target
            and call[0] != "print"] == [("disable", office_target), ("bootout", office_target)]
    if expected:
        assert result["failures"] == []
        assert clean == [(tmp_path,)]
    else:
        assert any(item["service"] == "relay-office" for item in result["failures"])
        assert clean == []


def test_restart_refuses_unconfirmed_remote_cancellation(tmp_path, monkeypatch):
    monkeypatch.setattr(sm, "service_specs", lambda root: {"bridge": ("bridge", [], 8790)})
    path = tmp_path / ".cache/service-manager/remote-cancel-uncertain.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pending": [{"host_id": "windows-office"}]}))
    out = sm.manage("restart", "all", tmp_path)
    assert not out["ok"] and "先確認工作站" in out["message"]
    assert any(d["id"] == "remote-cancel" for d in out["dependencies"])


def test_bridge_health_uses_configured_bind(monkeypatch):
    requested = []
    monkeypatch.setattr("fx.bridge.bindaddr.resolve_bind", lambda configured: (configured, None))
    monkeypatch.setattr(sm.config, "settings", lambda: {"bridge": {"bind": "192.0.2.4"}})
    def urlopen(url, timeout):
        requested.append(url)
        raise sm.urllib.error.HTTPError(url, 404, "Not Found", {}, None)
    monkeypatch.setattr(sm.urllib.request, "urlopen", urlopen)
    assert sm._health(8790, "bridge")[0]
    assert requested == ["http://192.0.2.4:8790/"]


def test_launchctl_print_pid_parser(monkeypatch):
    class Result:
        returncode = 0
        stdout = "gui/501/com.foo = {\n\tstate = running\n\tpid = 12345\n}"
    monkeypatch.setattr(sm, "_launchctl", lambda *a: Result())
    assert sm._pid("bridge") == 12345


def test_bridge_health_uses_current_address_when_configured_is_absent(monkeypatch):
    requested = []
    monkeypatch.setattr("fx.bridge.bindaddr.resolve_bind", lambda configured: ("172.20.10.2", "改用"))
    monkeypatch.setattr(sm.config, "settings", lambda: {"bridge": {"bind": "192.168.1.162"}})
    def urlopen(url, timeout):
        requested.append(url)
        raise sm.urllib.error.HTTPError(url, 404, "Not Found", {}, None)
    monkeypatch.setattr(sm.urllib.request, "urlopen", urlopen)
    assert sm._health(8790, "bridge")[0]
    assert requested == ["http://172.20.10.2:8790/"]


def test_bridge_collision_checks_configured_address(monkeypatch):
    requested = []
    class Conn:
        def __enter__(self): return self
        def __exit__(self, *args): pass
    monkeypatch.setattr("fx.bridge.bindaddr.resolve_bind", lambda configured: (configured, None))
    monkeypatch.setattr(sm.config, "settings", lambda: {"bridge": {"bind": "192.0.2.9"}})
    monkeypatch.setattr(sm.socket, "create_connection", lambda address, timeout: requested.append(address) or Conn())
    monkeypatch.setattr(sm, "_pid", lambda *args: None)
    item = sm._describe("bridge", {"bridge": ("bridge", [], 8790)})
    assert item["state"] == "unmanaged"
    assert requested == [("192.0.2.9", 8790)]


def test_stop_does_not_claim_unmanaged_port_stopped(monkeypatch):
    monkeypatch.setattr(sm, "_pid", lambda *args: None)
    monkeypatch.setattr(sm, "_loaded", lambda *args: False)
    monkeypatch.setattr(sm, "_describe", lambda *args: {"state": "unmanaged", "detail": "occupied"})
    monkeypatch.setattr(sm, "_launchctl", lambda *args: (_ for _ in ()).throw(AssertionError("must not bootout")))
    ok, detail = sm._stop_one("console", {"console": ("console", [], 8801)})
    assert not ok and "未受管理" in detail


def test_start_waits_for_existing_starting_process(monkeypatch):
    states = iter(("starting", "ready"))
    monkeypatch.setattr(sm, "_describe", lambda *args: {"pid": 456, "state": next(states)})
    assert sm._start_one("console", {"console": ("console", [], 8801)}) == (True, "已在運行並就緒")


def test_status_keeps_remote_cancel_dependency(tmp_path, monkeypatch):
    monkeypatch.setattr(sm, "service_specs", lambda root: {"bridge": ("bridge", [], 8790)})
    monkeypatch.setattr(sm, "_describe", lambda *args: {"id": "bridge", "name": "bridge", "state": "stopped", "detail": "", "pid": None})
    path = tmp_path / ".cache/service-manager/remote-cancel-uncertain.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pending": [{"host_id": "windows-office"}]}))
    result = sm.manage("status", "bridge", tmp_path)
    assert any(d["id"] == "remote-cancel" for d in result["dependencies"])
    assert result["overall"] == "degraded"


def test_stop_refuses_when_remote_cancellation_is_unconfirmed(tmp_path, monkeypatch):
    monkeypatch.setattr(sm, "service_specs", lambda root: {"console": ("console", [], 8801)})
    stopped = []
    monkeypatch.setattr(sm, "_stop_one", lambda *args: stopped.append(args) or (False, "still running"))
    monkeypatch.setattr(sm, "_describe", lambda *args: {"id": "console", "name": "console", "state": "starting", "detail": "", "pid": 99})
    path = tmp_path / ".cache/service-manager/remote-cancel-uncertain.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pending": [{"host_id": "windows-office"}]}))
    result = sm.manage("stop", "console", tmp_path)
    assert not result["ok"]
    assert "先確認工作站" in result["message"] and stopped == []


def test_quiesce_failure_does_not_stop_any_component(monkeypatch, tmp_path):
    specs = {"console": ("console", [], 8801), "bridge": ("bridge", [], 8790)}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs)
    monkeypatch.setattr(sm, "_pid", lambda *args: 4321)
    monkeypatch.setattr(sm, "_request_quiesce", lambda *args: (_ for _ in ()).throw(RuntimeError("active lease")))
    monkeypatch.setattr(sm, "_stop_one", lambda *args: (_ for _ in ()).throw(AssertionError("must not stop")))
    result = sm.manage("stop", "all", tmp_path)
    assert not result["ok"] and "active lease" in result["message"]


def test_all_stop_stops_at_first_failure_and_keeps_console(monkeypatch, tmp_path):
    specs = {service: (service, [], None) for service in sm.IDS}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs)
    monkeypatch.setattr(sm, "_pid", lambda *args: 123)
    monkeypatch.setattr(sm, "_request_quiesce", lambda *args: "valid-token")
    calls = []
    def stop(service, *_):
        calls.append(service)
        return (False, "still writing") if service == "shadow" else (True, "stopped")
    monkeypatch.setattr(sm, "_stop_one", stop)
    monkeypatch.setattr(sm, "_describe", lambda svc, *_: {"id": svc, "name": svc, "state": "ready", "detail": "", "pid": 123})
    monkeypatch.setattr(sm, "_release_quiesce", lambda token: None)
    result = sm.manage("stop", "all", tmp_path)
    assert not result["ok"] and calls == ["shadow"]
    assert "console" not in calls


def test_individual_shadow_stop_drains_admission_before_bootout(monkeypatch, tmp_path):
    from fx.operations.admission import AdmissionGate

    gate_root = tmp_path / "runs" / "_operations"
    gate = AdmissionGate(gate_root)
    monkeypatch.setattr(sm.config, "path", lambda key: str(tmp_path / "runs"))
    specs = {"shadow": ("shadow", [], None)}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs)
    monkeypatch.setattr(sm, "_pid", lambda *args: 123)
    monkeypatch.setattr(sm, "_loaded", lambda *args: True)
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service,
                                                                 "state": "ready", "detail": "", "pid": 123})
    entered = threading.Event()
    finish = threading.Event()
    gate_closed = threading.Event()
    original_write = AdmissionGate._write

    def observe_close(instance, state):
        result = original_write(instance, state)
        if state.get("closed"):
            gate_closed.set()
        return result

    monkeypatch.setattr(AdmissionGate, "_write", observe_close)

    def active_tick():
        with gate.work_lease("test-shadow-tick"):
            entered.set()
            finish.wait(5)

    tick = threading.Thread(target=active_tick)
    tick.start()
    assert entered.wait(2)
    stops = []
    monkeypatch.setattr(sm, "_stop_one", lambda service, *_: (stops.append(service) or True, "stopped"))
    result = {}
    manager = threading.Thread(target=lambda: result.update(sm.manage("stop", "shadow", tmp_path)))
    manager.start()
    try:
        assert gate_closed.wait(2)
        status = gate.status()
        assert status["closed"] and status["active_count"] == 1
        assert stops == []
    finally:
        finish.set()
        tick.join(2)
        manager.join(2)
    assert not tick.is_alive() and not manager.is_alive()
    assert result["ok"] and stops == ["shadow"]
    assert not gate.status()["closed"]


def test_shadow_admission_timeout_refuses_stop_and_reopens_gate(monkeypatch, tmp_path):
    from fx.operations.admission import AdmissionGate

    monkeypatch.setattr(sm.config, "path", lambda key: str(tmp_path / "runs"))
    gate = AdmissionGate(tmp_path / "runs" / "_operations")
    entered = threading.Event()
    finish = threading.Event()

    def active_tick():
        with gate.work_lease("test-shadow-tick"):
            entered.set()
            finish.wait(2)

    tick = threading.Thread(target=active_tick)
    tick.start()
    assert entered.wait(2)
    with pytest.raises(RuntimeError, match="still draining"):
        sm._close_shadow_admission(tmp_path, timeout=.02)
    assert not gate.status()["closed"]
    finish.set()
    tick.join(2)
    assert not tick.is_alive()


def test_offline_all_stop_refuses_running_persisted_work_and_reopens_gate(monkeypatch, tmp_path):
    from fx.operations.admission import AdmissionGate

    monkeypatch.setattr(sm, "service_specs", lambda root: {service: (service, [], None) for service in sm.IDS})
    monkeypatch.setattr(sm, "_pid", lambda *args: None)
    monkeypatch.setattr(sm, "_loaded", lambda *args: False)
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service,
        "state": "stopped", "detail": "offline", "pid": None})
    stopped = []
    monkeypatch.setattr(sm, "_stop_one", lambda service, *_: stopped.append(service) or (True, "stopped"))
    screen_state = tmp_path / "runs/_screen/jobs.json"
    screen_state.parent.mkdir(parents=True)
    screen_state.write_text(json.dumps({"schema": 1, "jobs": [{"state": "running"}]}))
    gate = AdmissionGate(tmp_path / "runs/_operations")
    result = sm.manage("stop", "all", tmp_path)
    assert not result["ok"] and "篩選佇列" in result["message"]
    assert stopped == [] and not gate.status()["closed"]


def test_offline_all_stop_drains_local_gate_before_stopping_services(monkeypatch, tmp_path):
    from fx.operations.admission import AdmissionGate
    from fx.operations import lifecycle

    specs = {service: (service, [], None) for service in sm.IDS}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs)
    monkeypatch.setattr(sm, "_pid", lambda *args: None)
    monkeypatch.setattr(sm, "_loaded", lambda *args: False)
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service,
        "state": "stopped", "detail": "offline", "pid": None})
    stopped = []
    def stop(service, *_args, quiesce_token=None):
        assert not gate.is_open()
        if service == "research":
            assert gate.owner_token() == quiesce_token
        stopped.append(service)
        return True, "stopped"
    monkeypatch.setattr(sm, "_stop_one", stop)
    monkeypatch.setattr(lifecycle, "mark_clean", lambda *args: None)
    gate = AdmissionGate(tmp_path / "runs/_operations")
    result = sm.manage("stop", "all", tmp_path)
    assert result["ok"] and stopped == list(sm.STOP_ORDER)
    assert not gate.status()["closed"]


def test_start_all_never_releases_foreign_admission_owner(monkeypatch, tmp_path):
    from fx.operations.admission import AdmissionGate

    monkeypatch.setattr(sm, "service_specs", lambda root: {"console": ("console", [], None)})
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service,
        "state": "stopped", "detail": "offline", "pid": None})
    gate = AdmissionGate(tmp_path / "runs/_operations")
    foreign = "foreign-owner-token-is-long-enough"
    gate.close(foreign)
    started = []
    monkeypatch.setattr(sm, "_start_one", lambda *args: started.append(True) or (True, "started"))
    result = sm.manage("start", "all", tmp_path)
    assert not result["ok"] and "其他 owner" in result["message"]
    assert not started and gate.owner_token() == foreign


def test_start_all_releases_only_manager_persisted_admission_owner(monkeypatch, tmp_path):
    from fx.operations.admission import AdmissionGate
    from fx.operations import lifecycle, manager_snapshot

    monkeypatch.setattr(sm, "service_specs", lambda root: {"console": ("console", [], None)})
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service,
        "state": "ready", "detail": "online", "pid": 123})
    monkeypatch.setattr(sm, "_start_one", lambda *args: (True, "started"))
    monkeypatch.setattr(sm, "_pid", lambda *args: 123)
    monkeypatch.setattr(sm, "_enable_manager_ui", lambda *args: True)
    monkeypatch.setattr(manager_snapshot, "operations_snapshot", lambda root: {"services": []})
    monkeypatch.setattr(lifecycle, "set_armed", lambda *args: None)
    gate = AdmissionGate(tmp_path / "runs/_operations")
    owned = "manager-owned-token-value-0123456789"
    gate.close(owned)
    sm._remember_admission_token(tmp_path, owned, "console-quiesce")
    released = []
    monkeypatch.setattr(sm, "_release_quiesce", lambda token, root=sm.ROOT: released.append(token))
    result = sm.manage("start", "all", tmp_path)
    assert result["ok"] and released == [owned]


def test_quiesce_failure_releases_only_request_token_without_displaying_it(monkeypatch, tmp_path):
    token = "manager-request-token-value-0123456789"
    monkeypatch.setattr(sm.secrets, "token_urlsafe", lambda _n: token)
    monkeypatch.setattr(sm, "_gate_owner_token", lambda root: None)
    monkeypatch.setattr(sm, "_managed_admission_token", lambda root: None)
    monkeypatch.setattr(sm, "_http_api", lambda *args, **kwargs:
        (_ for _ in ()).throw(sm.ConsoleApiError(409, {"token": token, "error": "drain timeout"}, "unsafe detail")))
    released = []
    monkeypatch.setattr(sm, "_release_quiesce", lambda received, root=sm.ROOT: released.append(received))
    with pytest.raises(RuntimeError) as error:
        sm._request_quiesce(["console"], tmp_path)
    assert released == [token]
    assert token not in str(error.value) and "drain timeout" in str(error.value)
    sm._forget_admission_token(tmp_path, token)


def test_single_service_start_arms_lifecycle_and_clean_stop_keeps_manager_ui(monkeypatch, tmp_path):
    from fx.operations.lifecycle import read_recovery
    from fx.operations import manager_snapshot

    specs = {"cot-poll": ("COT poll", [], None)}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs)
    monkeypatch.setattr(sm, "_start_one", lambda *args: (True, "started"))
    monkeypatch.setattr(sm, "_pid", lambda *args: 123)
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service, "state": "ready", "detail": "", "pid": 123})
    monkeypatch.setattr(manager_snapshot, "operations_snapshot", lambda root: {"services": [{"id": "cot-poll", "state": "ready"}]})
    started = sm.manage("start", "cot-poll", tmp_path)
    assert started["ok"] and read_recovery(tmp_path)["armed"] is True

    all_specs = {"console": ("console", [], 8801), "bridge": ("bridge", [], 8790)}
    monkeypatch.setattr(sm, "service_specs", lambda root: all_specs)
    monkeypatch.setattr(sm, "_pid", lambda *args: 4321)
    monkeypatch.setattr(sm, "_request_quiesce", lambda *args: "valid-token")
    monkeypatch.setattr(sm, "_stop_one", lambda *args, **kwargs: (True, "stopped"))
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service, "state": "stopped", "detail": "", "pid": None})
    monkeypatch.setattr(sm, "_disable_manager_ui", lambda *args: (_ for _ in ()).throw(AssertionError("UI must remain")))
    monkeypatch.setattr(sm, "_release_quiesce", lambda token: None)
    stopped = sm.manage("stop", "all", tmp_path)
    assert stopped["ok"] and read_recovery(tmp_path)["state"] == "clean"


def test_single_service_action_reports_full_system_state(tmp_path, monkeypatch):
    specs = {"console": ("console", [], 8801), "bridge": ("bridge", [], 8790)}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs)
    monkeypatch.setattr(sm, "_stop_one", lambda service, *args: (True, "stopped"))
    monkeypatch.setattr(sm, "_describe", lambda service, *args: {
        "id": service, "name": service, "state": "stopped" if service == "console" else "ready",
        "detail": "", "pid": None if service == "console" else 4321})
    result = sm.manage("stop", "console", tmp_path)
    assert [item["id"] for item in result["services"]] == ["console", "bridge"]
    assert result["overall"] == "degraded"
    assert result["busy"]["services"] == ["console"]


def test_service_runner_reaps_managed_child():
    runner = Path(__file__).parents[1] / "scripts/service_runner.py"
    proc = subprocess.Popen([sys.executable, str(runner), "--", sys.executable, "-c", "import time; time.sleep(60)"])
    time.sleep(.3)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=5) == 0


def test_launchd_plist_associates_local_network_bundle(tmp_path):
    launcher = tmp_path / "SystemManager"
    launcher.touch()
    # Plist creation is read-only with respect to services; this substitutes an installed app path.
    original = sm._service_launcher
    sm._service_launcher = lambda: launcher
    try:
        path = sm._write_plist("bridge", ("bridge", ["/usr/bin/python3", "-c", "pass"], 8790), tmp_path)
    finally:
        sm._service_launcher = original
    import plistlib
    payload = plistlib.loads(path.read_bytes())
    assert payload["AssociatedBundleIdentifiers"] == ["local.fxmanager"]
    assert payload["ProgramArguments"][:3] == [str(launcher), "--run-service", "bridge"]
    assert payload["KeepAlive"] == {"SuccessfulExit": False}
    assert payload["RunAtLoad"] is True
    assert path.parent == sm.manager_dir(tmp_path) / "LaunchAgents"
    assert "--managed" in payload["ProgramArguments"]


def test_manager_ui_login_plist_is_separate_and_run_once(tmp_path, monkeypatch):
    bundle = tmp_path / "外匯系統管理.app"
    launcher = bundle / "Contents" / "MacOS" / "SystemManager"
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    monkeypatch.setattr(sm, "_service_launcher", lambda: launcher)
    path = sm._write_manager_ui_plist(tmp_path)
    payload = __import__("plistlib").loads(path.read_bytes())
    assert payload["Label"] == sm.manager_label(tmp_path)
    assert payload["ProgramArguments"] == ["/usr/bin/open", "-g", str(bundle)]
    assert payload["RunAtLoad"] is True and payload["KeepAlive"] is False


def test_cot_daemons_keep_low_cpu_priority(tmp_path, monkeypatch):
    launcher = tmp_path / "SystemManager"; launcher.touch()
    monkeypatch.setattr(sm, "_service_launcher", lambda: launcher)
    monkeypatch.setattr(sm, "_launch_agents_dir", lambda _root: tmp_path / "LaunchAgents")
    poll = sm._write_plist("cot-poll", sm.service_specs()["cot-poll"], tmp_path)
    sync = sm._write_plist("cot-sync", sm.service_specs()["cot-sync"], tmp_path)
    import plistlib
    assert plistlib.loads(poll.read_bytes())["Nice"] == 15
    assert plistlib.loads(sync.read_bytes())["Nice"] == 16


def test_office_plist_uses_one_trusted_settings_snapshot_and_writes_path_receipt(tmp_path, monkeypatch):
    import plistlib
    from fx.operations.office_relay import office_relay_config, office_relay_record_path

    settings = {"bridge": {"port": 8791, "bind": "127.0.0.1"},
                "shadow": {"workers": {"windows-office": {
                    "host": "100.64.1.2", "user": "office-user", "enabled": True,
                    "port": 2222, "identity_file": str(tmp_path / "identity file"),
                    "known_hosts_file": str(tmp_path / "known hosts"),
                    "connect_timeout_s": 9, "host_key_alias": "office-node"}}}}
    reads = []
    monkeypatch.setattr(sm.config, "settings", lambda: (reads.append(1) or settings))
    monkeypatch.setattr("fx.shadow.hosts.shutil.which", lambda _name: "/usr/bin/ssh")
    launcher = tmp_path / "SystemManager"
    launcher.touch()
    monkeypatch.setattr(sm, "_service_launcher", lambda: launcher)
    monkeypatch.setattr(sm, "_launch_agents_dir", lambda _root: sm.manager_dir(tmp_path) / "LaunchAgents")
    supplied = ["/tmp/untrusted-ssh", "-v"]

    path = sm._write_plist("relay-office", ("Office", supplied, None), tmp_path)
    payload = plistlib.loads(path.read_bytes())
    cfg = office_relay_config(settings)
    args = payload["ProgramArguments"]
    assert reads == [1]
    assert args[-len(cfg.argv()):] == cfg.argv()
    assert args[args.index("--wait-host") + 1] == cfg.wait_host
    assert args[args.index("--wait-port") + 1] == str(cfg.bridge_port)
    assert supplied[0] not in args
    receipt = office_relay_record_path(tmp_path)
    assert receipt.is_file() and receipt.stat().st_mode & 0o777 == 0o600


def test_office_plist_publish_failure_restores_previous_path_receipt(tmp_path, monkeypatch):
    import plistlib
    from fx.operations.office_relay import office_relay_config, office_relay_record_path, write_office_relay_record

    settings = {"bridge": {"port": 8791, "bind": "127.0.0.1"},
                "shadow": {"workers": {"windows-office": {
                    "host": "100.64.1.2", "user": "office-user", "enabled": True,
                    "port": 2222, "identity_file": str(tmp_path / "identity"),
                    "known_hosts_file": str(tmp_path / "known_hosts")}}}}
    monkeypatch.setattr(sm.config, "settings", lambda: settings)
    monkeypatch.setattr("fx.shadow.hosts.shutil.which", lambda _name: "/usr/bin/ssh")
    launcher = tmp_path / "SystemManager"
    launcher.touch()
    monkeypatch.setattr(sm, "_service_launcher", lambda: launcher)
    agents = sm.manager_dir(tmp_path) / "LaunchAgents"
    monkeypatch.setattr(sm, "_launch_agents_dir", lambda _root: agents)
    agents.mkdir(parents=True)
    plist = agents / f"{sm.label_for('relay-office', tmp_path)}.plist"
    plist.write_bytes(b"old plist")
    receipt = office_relay_record_path(tmp_path)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    old_cfg = office_relay_config({**settings, "bridge": {"port": 8792, "bind": "127.0.0.1"}})
    write_office_relay_record(receipt, old_cfg)
    old_record = receipt.read_bytes()
    real_replace = sm.os.replace
    def fail_plist_replace(source, destination):
        if Path(destination) == plist:
            raise OSError("simulated plist publication failure")
        return real_replace(source, destination)
    monkeypatch.setattr(sm.os, "replace", fail_plist_replace)
    with pytest.raises(OSError, match="simulated plist"):
        sm._write_plist("relay-office", ("Office", ["/tmp/untrusted"], None), tmp_path)
    assert plist.read_bytes() == b"old plist"
    assert receipt.read_bytes() == old_record
    assert not list(receipt.parent.glob("*.backup"))


def _office_recovery_manager_fixture(tmp_path, monkeypatch, *, record=True, tilde_template=False):
    """Build a launchd-free Office manager fixture backed by the real path receipt."""
    from fx.operations.office_relay import office_relay_config, office_relay_record_path, write_office_relay_record

    monkeypatch.setenv("FX_TEST_OFFICE_IDENTITY", str(tmp_path / "identity file"))
    monkeypatch.setenv("FX_TEST_OFFICE_KNOWN_HOSTS", str(tmp_path / "known hosts"))
    identity_template = "$FX_TEST_OFFICE_IDENTITY"
    if tilde_template:
        import pwd
        username = pwd.getpwuid(os.getuid()).pw_name
        monkeypatch.setenv("FX_TEST_OFFICE_USERNAME", username)
        identity_template = "~${FX_TEST_OFFICE_USERNAME}/.ssh/office_identity"
    settings = {"bridge": {"port": 8791, "bind": "127.0.0.1"},
                "shadow": {"workers": {"windows-office": {
                    "host": "100.64.1.2", "user": "office-user", "enabled": True,
                    "port": 2222, "identity_file": identity_template,
                    "known_hosts_file": "${FX_TEST_OFFICE_KNOWN_HOSTS}",
                    "connect_timeout_s": 9, "host_key_alias": "office-node"}}}}
    monkeypatch.setattr(sm.config, "settings", lambda: settings)
    monkeypatch.setattr("fx.shadow.hosts.shutil.which", lambda _name: "/usr/bin/ssh")
    launcher = tmp_path / "SystemManager"
    launcher.touch()
    monkeypatch.setattr(sm, "_service_launcher", lambda: launcher)
    agents = sm.manager_dir(tmp_path) / "LaunchAgents"
    monkeypatch.setattr(sm, "_launch_agents_dir", lambda _root: agents)
    cfg = office_relay_config(settings)
    receipt = office_relay_record_path(tmp_path)
    if record:
        write_office_relay_record(receipt, cfg)
    monkeypatch.delenv("FX_TEST_OFFICE_IDENTITY")
    monkeypatch.delenv("FX_TEST_OFFICE_KNOWN_HOSTS")
    if tilde_template:
        monkeypatch.delenv("FX_TEST_OFFICE_USERNAME")
    return settings, cfg, receipt, agents, launcher


def test_start_office_recovers_unresolved_paths_from_valid_managed_record(tmp_path, monkeypatch):
    import plistlib

    _settings, cfg, receipt, _agents, launcher = _office_recovery_manager_fixture(tmp_path, monkeypatch)
    receipt_stat = receipt.stat()
    receipt_bytes = receipt.read_bytes()
    office_states = iter([{"pid": None, "state": "stopped", "detail": ""},
                          {"pid": 4567, "state": "ready", "detail": ""}])
    def describe(service, *_args, **_kwargs):
        if service == "relay-office":
            return next(office_states, {"pid": 4567, "state": "ready", "detail": ""})
        return {"pid": None, "state": "stopped", "detail": ""}
    monkeypatch.setattr(sm, "_describe", describe)
    monkeypatch.setattr(sm, "_loaded", lambda *_args, **_kwargs: False)
    calls = []
    class Result:
        returncode = 0
        stdout = stderr = ""
    monkeypatch.setattr(sm, "_launchctl", lambda *args, **kwargs: calls.append(args) or Result())

    ok, _message = sm._start_one("relay-office", {"relay-office": ("Office", [], None)}, tmp_path)

    assert ok
    assert calls[0][0] == "enable"
    assert any(call[0] == "bootstrap" for call in calls)
    payload = plistlib.loads((sm.manager_dir(tmp_path) / "LaunchAgents" /
                              f"{sm.label_for('relay-office', tmp_path)}.plist").read_bytes())
    wrapped = sm._managed_command("relay-office", cfg.argv(), tmp_path, office_cfg=cfg)
    assert payload["ProgramArguments"] == [str(launcher), "--run-service", "relay-office", *wrapped]
    assert receipt.read_bytes() == receipt_bytes
    assert receipt.stat().st_ino == receipt_stat.st_ino


@pytest.mark.parametrize("invalid_record", ["missing", "tampered", "wrong_mode", "identity_mismatch", "malformed"])
def test_start_office_rejects_invalid_recovery_record_without_launchctl_or_stop(
        tmp_path, monkeypatch, invalid_record):
    from fx.operations.office_relay import office_relay_record_path

    settings, _cfg, receipt, _agents, _launcher = _office_recovery_manager_fixture(
        tmp_path, monkeypatch, record=invalid_record != "missing")
    if invalid_record == "tampered":
        receipt.write_bytes(receipt.read_bytes().replace(b"identity file", b"other file"))
    elif invalid_record == "wrong_mode":
        receipt.chmod(0o644)
    elif invalid_record == "identity_mismatch":
        changed = dict(settings)
        changed["bridge"] = {**settings["bridge"], "port": 8792}
        monkeypatch.setattr(sm.config, "settings", lambda: changed)
    elif invalid_record == "malformed":
        receipt.write_text("{not-json", encoding="utf-8")
    assert office_relay_record_path(tmp_path) == receipt
    monkeypatch.setattr(sm, "_describe", lambda *_args, **_kwargs: {"pid": None, "state": "stopped", "detail": ""})
    calls = []
    monkeypatch.setattr(sm, "_launchctl", lambda *args, **kwargs: calls.append(args))
    stopped = []
    monkeypatch.setattr(sm, "_stop_one", lambda *args, **kwargs: stopped.append(args) or (True, "stopped"))

    try:
        result = sm._start_one("relay-office", {"relay-office": ("Office", [], None)}, tmp_path)
        message = " ".join(str(part) for part in result)
    except (OSError, RuntimeError, ValueError) as exc:
        message = str(exc)

    assert "補齊環境變數" in message
    assert "重新安裝" in message
    assert calls == []
    assert stopped == []

    # The restart entry point must reject the same record before it stops the
    # currently running Office relay. It reports a structured failure result.
    restart_stops = []
    monkeypatch.setattr(sm, "_pid", lambda *_args, **_kwargs: 4567)
    monkeypatch.setattr(sm, "_loaded", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(sm, "_stop_one", lambda service, *args, **kwargs:
                        restart_stops.append(service) or (True, "stopped"))
    restart = sm.manage("restart", "relay-office", tmp_path)
    assert restart["ok"] is False
    assert "補齊環境變數" in restart["message"]
    assert "重新安裝" in restart["message"]
    assert restart_stops == []
    assert calls == []


def test_restart_all_preflights_office_record_before_stopping_services(tmp_path, monkeypatch):
    _office_recovery_manager_fixture(tmp_path, monkeypatch, record=False)
    stopped = []
    monkeypatch.setattr(sm, "_pid", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(sm, "_loaded", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(sm, "_stop_one", lambda service, *args, **kwargs:
                        stopped.append(service) or (True, "stopped"))
    monkeypatch.setattr(sm, "_describe", lambda *_args, **_kwargs: {"pid": None, "state": "stopped", "detail": ""})

    try:
        result = sm.manage("restart", "all", tmp_path)
        message = json.dumps(result, ensure_ascii=False)
    except (OSError, RuntimeError, ValueError) as exc:
        message = str(exc)

    assert stopped == []
    assert "補齊環境變數" in message
    assert "重新安裝" in message


def test_start_office_with_expanded_environment_paths_writes_record_and_plist(tmp_path, monkeypatch):
    import plistlib
    from fx.operations.office_relay import office_relay_config, office_relay_record_path, resolve_office_relay_config

    settings, cfg, receipt, _agents, launcher = _office_recovery_manager_fixture(tmp_path, monkeypatch, record=False)
    monkeypatch.setenv("FX_TEST_OFFICE_IDENTITY", str(tmp_path / "identity file"))
    monkeypatch.setenv("FX_TEST_OFFICE_KNOWN_HOSTS", str(tmp_path / "known hosts"))
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text("stale corrupt receipt", encoding="utf-8")
    states = iter([{"pid": None, "state": "stopped", "detail": ""},
                   {"pid": 4567, "state": "ready", "detail": ""}])
    monkeypatch.setattr(sm, "_describe", lambda *_args, **_kwargs: next(states))
    monkeypatch.setattr(sm, "_loaded", lambda *_args, **_kwargs: False)
    class Result:
        returncode = 0
        stdout = stderr = ""
    monkeypatch.setattr(sm, "_launchctl", lambda *args, **kwargs: Result())

    ok, _message = sm._start_one("relay-office", {"relay-office": ("Office", [], None)}, tmp_path)

    assert ok
    assert office_relay_record_path(tmp_path).is_file()
    receipt_stat = office_relay_record_path(tmp_path).stat()
    assert receipt_stat.st_mode & 0o777 == 0o600
    assert receipt.read_text(encoding="utf-8") != "stale corrupt receipt"
    monkeypatch.delenv("FX_TEST_OFFICE_IDENTITY")
    monkeypatch.delenv("FX_TEST_OFFICE_KNOWN_HOSTS")
    fallback_cfg = office_relay_config(settings, allow_typed_fallback=True)
    assert resolve_office_relay_config(fallback_cfg, office_relay_record_path(tmp_path)).argv() == cfg.argv()
    payload = plistlib.loads((sm.manager_dir(tmp_path) / "LaunchAgents" /
                              f"{sm.label_for('relay-office', tmp_path)}.plist").read_bytes())
    assert payload["ProgramArguments"] == [str(launcher), "--run-service", "relay-office",
                                           *sm._managed_command("relay-office", cfg.argv(), tmp_path, office_cfg=cfg)]


def test_service_specs_and_start_office_accept_tilde_env_template_with_record(tmp_path, monkeypatch):
    import plistlib
    from fx.operations import manager_snapshot

    _settings, cfg, receipt, _agents, launcher = _office_recovery_manager_fixture(
        tmp_path, monkeypatch, tilde_template=True)
    office_states = iter([{"pid": None, "state": "stopped", "detail": ""},
                          {"pid": 4567, "state": "ready", "detail": ""}])
    def describe(service, *_args, **_kwargs):
        if service == "relay-office":
            return next(office_states, {"pid": 4567, "state": "ready", "detail": ""})
        return {"pid": None, "state": "stopped", "detail": ""}
    monkeypatch.setattr(sm, "_describe", describe)
    class Result:
        returncode = 0
        stdout = stderr = ""
    launch_calls = []
    monkeypatch.setattr(sm, "_launchctl", lambda *args, **kwargs: launch_calls.append(args) or Result())
    monkeypatch.setattr(sm, "_pid", lambda *_args, **_kwargs: 4567)
    monkeypatch.setattr(sm, "_loaded", lambda *_args, **_kwargs: True)
    stop_calls = []
    monkeypatch.setattr(sm, "_stop_one", lambda service, *_args, **_kwargs:
                        stop_calls.append(service) or (True, "stopped"))
    monkeypatch.setattr(manager_snapshot, "operations_snapshot", lambda _root: {
        "services": [{"id": "relay-office", "state": "ready"}]})

    result = sm.manage("restart", "relay-office", tmp_path)

    assert result["ok"], result["message"]
    assert stop_calls == ["relay-office"]
    assert any(call[0] == "bootstrap" for call in launch_calls)
    assert receipt.is_file() and receipt.stat().st_mode & 0o777 == 0o600
    payload = plistlib.loads((sm.manager_dir(tmp_path) / "LaunchAgents" /
                              f"{sm.label_for('relay-office', tmp_path)}.plist").read_bytes())
    assert payload["ProgramArguments"] == [str(launcher), "--run-service", "relay-office",
                                           *sm._managed_command("relay-office", cfg.argv(), tmp_path, office_cfg=cfg)]


def test_status_reports_legacy_cot_process_alongside_managed_service(monkeypatch):
    class Result:
        returncode = 0
        stdout = "5151 1 /usr/bin/python3 /usr/bin/python3 scripts/cot_poll_live.py --once\n"
    monkeypatch.setattr(sm.subprocess, "run", lambda *a, **k: Result())
    sm._PROCESS_TABLE = None
    monkeypatch.setattr(sm, "_process_cwd", lambda pid: "/tmp/research-root")
    monkeypatch.setattr(sm, "_pid", lambda *a: 4141)
    monkeypatch.setattr(sm, "_health", lambda *a: (True, "ready"))
    row = sm._describe("cot-poll", {"cot-poll": ("COT", [], None)}, "/tmp/research-root")
    assert row["pid"] == 4141 and row["state"] == "ready"
    assert "5151" in row["unmanaged_process"]


@pytest.mark.parametrize(("executable", "command", "cwd", "expected"), [
    ("/usr/bin/python3", "/usr/bin/python3 -m pytest -k cot_poll_live.py", "/tmp/research-root", False),
    ("/bin/sh", "/bin/sh -c 'python scripts/cot_poll_live.py --once'", "/tmp/research-root", False),
    ("/usr/bin/python3", "/usr/bin/python3 scripts/cot_poll_live.py --once", "/tmp/other-project", False),
    ("/usr/bin/python3", "/usr/bin/python3 scripts/cot_poll_live.py --once", "/tmp/research-root", True),
    ("/usr/bin/python3", "/usr/bin/python3 /tmp/research-root/scripts/cot_poll_live.py --once", "/tmp", True),
])
def test_unmanaged_process_requires_exact_entrypoint_and_checkout(executable, command, cwd, expected,
                                                                   monkeypatch):
    monkeypatch.setattr(sm, "_process_cwd", lambda _pid: cwd)
    assert sm._is_unmanaged_service_entry("cot-poll", executable, command, "/tmp/research-root", 9001) is expected


def test_local_api_token_regex_matches_rendered_index(monkeypatch):
    class Response:
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self, *_): return self.body
    calls = []
    monkeypatch.setattr(sm, "_api_base", lambda: "http://127.0.0.1:8801")
    monkeypatch.setattr(sm.urllib.request, "urlopen", lambda request, **kwargs:
        calls.append(request) or Response(b'{"ok":true}') if isinstance(request, sm.urllib.request.Request)
        else Response(b'<meta name="fx-token" content="actual-secret">'))
    assert sm._http_api("POST", "/api/operations/pull", {}) == {"ok": True}
    assert calls[0].get_header("X-fx-token") == "actual-secret"


def test_batch_cli_cas_payload_handles_queued_and_active(monkeypatch):
    identity = {"manifest_sha256": "a" * 64, "batch_number": 3,
                "session_generation": "g1", "row_id": "r1", "round": 2}
    snapshots = {"/api/batches/q/pause": ("queued-v1", identity),
                 "/api/batches/a/cancel": ("active-v1", {**identity, "plan_id": "plan-1"})}

    calls = []
    def api(method, path, body=None):
        calls.append((method, path, body))
        version, row = snapshots[path]
        assert method == "POST" and body["version"] == version and body["request_id"]
        return {"ok": True, "batch": row}

    monkeypatch.setattr(sm, "_http_api", api)
    sm._batch_cli("pause", ["q"], version="queued-v1", identity=identity)
    queued = calls[-1][2]
    assert queued == {**identity, "version": "queued-v1", "request_id": queued["request_id"]}
    active_identity = {**identity, "plan_id": "plan-1"}
    sm._batch_cli("cancel", ["a"], version="active-v1", identity=active_identity)
    active = calls[-1][2]
    assert active == {**active_identity, "version": "active-v1", "request_id": active["request_id"]}


def test_batch_cli_submits_displayed_version_and_request_id(monkeypatch):
    calls = []
    def api(method, path, body=None):
        calls.append((method, path, body))
        return {"ok": True}
    monkeypatch.setattr(sm, "_http_api", api)
    sm._batch_cli("pause", ["native:q"], version="v1", request_id="req-1")
    assert calls == [
        ("POST", "/api/batches/native%3Aq/pause", {"version": "v1", "request_id": "req-1"}),
    ]


def test_batch_cli_preserves_stale_version_conflict(monkeypatch):
    calls = []
    def api(method, path, body=None):
        calls.append((method, path, body))
        raise sm.ConsoleApiError(409, {"ok": False, "message": "畫面版本已過期", "receipt": None}, "conflict")
    monkeypatch.setattr(sm, "_http_api", api)
    result = sm._batch_cli("pause", ["batch-1"], version="old", request_id="req-1")
    assert result["ok"] is False
    assert "過期" in result["message"]
    assert len(calls) == 1


def test_batch_cli_offline_pause_requires_explicit_confirmation_and_local_match(monkeypatch):
    row = {"version": "v1", "stale": False, "available_actions": ["pause"],
           "native_plan": {"id": None}, "manifest_sha256": "m", "batch_number": 1,
           "session_generation": "s", "row_id": "r", "round": "first"}
    class Local:
        def detail(self, _batch_id): return row
        def control(self, _batch_id, action, body): return {"ok": True, "action": action, "body": body}
    monkeypatch.setattr(sm, "_offline_batches", lambda: Local())
    monkeypatch.setattr(sm, "_http_api", lambda *a, **k: (_ for _ in ()).throw(sm.ConsoleUnavailable()))
    with pytest.raises(RuntimeError, match="明確確認"):
        sm._batch_cli("pause", ["batch-1"], version="v1")
    result = sm._batch_cli("pause", ["batch-1"], version="v1", request_id="req", offline_confirm=True)
    assert result["ok"] is True and result["body"]["version"] == "v1"
    assert result["body"]["request_id"] == "req"


def test_batch_cli_never_falls_back_after_ambiguous_transport_error(monkeypatch):
    monkeypatch.setattr(sm, "_offline_batches", lambda: pytest.fail("offline fallback must not run"))
    monkeypatch.setattr(sm, "_http_api", lambda *a, **k: (_ for _ in ()).throw(TimeoutError("uncertain")))
    with pytest.raises(TimeoutError):
        sm._batch_cli("pause", ["batch-1"], version="v1", offline_confirm=True)


def test_offline_batch_listing_exposes_only_fresh_local_pause(monkeypatch):
    rows = [
        {"id": "local", "stale": False, "available_actions": ["pause", "cancel"],
         "native_plan": {"id": None}, "control": {"available": True}},
        {"id": "native", "stale": False, "available_actions": ["pause"],
         "native_plan": {"id": "p"}, "control": {"available": False}},
        {"id": "stale", "stale": True, "available_actions": ["pause"],
         "native_plan": {"id": None}, "control": {"available": True}},
    ]
    class Local:
        def listing(self): return {"batches": rows}
    monkeypatch.setattr(sm, "_offline_batches", lambda: Local())
    listing = sm._offline_batch_listing()["batches"]
    assert listing[0]["available_actions"] == ["pause"]
    assert listing[0]["control"]["available"] is True
    assert listing[1]["available_actions"] == [] and listing[1]["control"]["available"] is False
    assert listing[2]["available_actions"] == []


def test_batch_cli_main_parses_version_flags_after_batch_id(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(sm, "_http_api", lambda method, path, body=None: calls.append((method, path, body)) or {"ok": True})
    assert sm.main(["--json", "batch", "pause", "batch-1", "--version", "v1", "--request-id", "r1"]) == 0
    assert calls == [("POST", "/api/batches/batch-1/pause", {"version": "v1", "request_id": "r1"})]
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_batch_cli_main_keeps_http_conflict_as_nonzero_json(monkeypatch, capsys):
    monkeypatch.setattr(sm, "_http_api", lambda *a, **k: (_ for _ in ()).throw(
        sm.ConsoleApiError(409, {"error": "過期"}, "HTTP 409")))
    assert sm.main(["--json", "batch", "pause", "batch-1", "--version", "v1"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["ok"] is False and output["message"] == "過期"


def test_overview_offline_snapshot_includes_filtered_batch_controls(monkeypatch, capsys):
    from types import SimpleNamespace

    from fx.operations import manager_snapshot
    monkeypatch.setattr(sm, "_http_api", lambda *a, **k: (_ for _ in ()).throw(sm.ConsoleUnavailable()))
    monkeypatch.setattr(sm, "manage", lambda *a, **k: {"ok": True, "services": []})
    listing = {"batches": [{"id": "b1", "version": "v1", "available_actions": ["pause"],
                            "control_reason": "離線暫停", "stale": False}]}
    monkeypatch.setattr(sm, "_offline_batches", lambda: SimpleNamespace(listing=lambda: listing))
    monkeypatch.setattr(manager_snapshot, "present_snapshot", lambda value, root=None: value)
    assert sm.main(["--json", "overview"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["batches"]["batches"][0]["available_actions"] == ["pause"]


def test_demo_uses_market_only_ssh_relay_and_office_uses_reverse_forward():
    specs = sm.service_specs()
    demo = specs["relay-demo"][1]
    assert "bridge_ssh_relay.py" in demo[-2] and demo[-1] == "windows-mt4"
    assert "-R" not in demo and "-L" not in demo
    office = specs["relay-office"][1]
    office_ssh = office
    assert "-p" in office_ssh and office_ssh[office_ssh.index("-p") + 1] == "22"
    assert "HostKeyAlias=[127.0.0.1]:9090" in office_ssh
    assert office_ssh[-1] == "fxoffice@100.86.44.110"
    assert "-N" in office_ssh and "-R" in office_ssh and "ExitOnForwardFailure=yes" in office_ssh
    assert any(isinstance(part, str) and part.startswith("127.0.0.1:80:127.0.0.1:") for part in office_ssh)
    assert "ClearAllForwardings=yes" not in office_ssh


def test_service_runner_heartbeats_child_then_closes_stdin(tmp_path):
    child = tmp_path / "fake_child.py"
    log = tmp_path / "events.log"
    child.write_text(textwrap.dedent("""
        import pathlib, sys
        path = pathlib.Path(sys.argv[1])
        for line in sys.stdin:
            with path.open('a') as f: f.write(line.strip() + '\\n')
        with path.open('a') as f: f.write('EOF\\n')
    """))
    runner = Path(__file__).parents[1] / "scripts/service_runner.py"
    proc = subprocess.Popen([sys.executable, str(runner), "--heartbeat-stdin", "--", sys.executable, str(child), str(log)])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and (not log.exists() or "PING" not in log.read_text()): time.sleep(.1)
    assert log.exists() and "PING" in log.read_text()
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=5) == 0
    assert log.read_text().splitlines()[-1] == "EOF"


def test_managed_runner_reaps_child_tree_when_host_dies(tmp_path):
    runner = Path(__file__).parents[1] / "scripts/service_runner.py"
    child = tmp_path / "child.py"
    child_pid = tmp_path / "child.pid"
    child.write_text("import os,pathlib,time; pathlib.Path(%r).write_text(str(os.getpid())); time.sleep(60)" % str(child_pid))
    host = tmp_path / "host.py"
    host_runner = tmp_path / "runner.pid"
    host.write_text(textwrap.dedent(f"""
        import pathlib, subprocess, sys, time
        p = subprocess.Popen([sys.executable, {str(runner)!r}, '--managed', '--service', 'test',
            '--lock-file', {str(tmp_path / 's.lock')!r}, '--state-file', {str(tmp_path / 's.json')!r},
            '--', sys.executable, {str(child)!r}])
        pathlib.Path({str(host_runner)!r}).write_text(str(p.pid))
        while True: time.sleep(1)
    """))
    proc = subprocess.Popen([sys.executable, str(host)])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not child_pid.exists(): time.sleep(.05)
    assert child_pid.exists()
    child_id = int(child_pid.read_text())
    proc.kill(); proc.wait(timeout=5)
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline and sm._pid_alive(child_id): time.sleep(.1)
    assert not sm._pid_alive(child_id)


def test_duplicate_managed_activation_retries_after_owner_releases_lock(tmp_path):
    runner = Path(__file__).parents[1] / "scripts/service_runner.py"
    argv = [sys.executable, str(runner), "--managed", "--service", "test",
            "--lock-file", str(tmp_path / "owner.lock"), "--state-file", str(tmp_path / "owner.json"),
            "--", sys.executable, "-c", "import time; time.sleep(60)"]
    owner = subprocess.Popen(argv)
    state_path = tmp_path / "owner.json"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try: state = json.loads(state_path.read_text())
        except (OSError, ValueError): state = {}
        if state.get("child_pid"): break
        time.sleep(.05)
    child_id = state["child_pid"]
    receipt = state_path.read_bytes()
    duplicate = subprocess.run(argv, timeout=3)
    assert duplicate.returncode == 75 and sm._pid_alive(child_id)
    assert state_path.read_bytes() == receipt
    owner.send_signal(signal.SIGTERM); owner.wait(timeout=5)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and sm._pid_alive(child_id): time.sleep(.1)
    assert not sm._pid_alive(child_id)
    retry = subprocess.Popen(argv)
    deadline = time.monotonic() + 5
    next_state = {}
    while time.monotonic() < deadline:
        try: next_state = json.loads(state_path.read_text())
        except (OSError, ValueError): next_state = {}
        if next_state.get("child_pid") and next_state["child_pid"] != child_id: break
        time.sleep(.05)
    assert next_state.get("child_pid") and next_state["child_pid"] != child_id
    retry.send_signal(signal.SIGTERM); retry.wait(timeout=5)


def test_http_relay_releases_loopback_port_after_market_lease_timeout():
    script = Path(__file__).parents[1] / "mt4/http80_relay.py"
    spec = importlib.util.spec_from_file_location("market_http80_relay", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class Channel:
        closed = threading.Event()
        last_lease = time.monotonic() - 1

    address = []
    server_thread = threading.Thread(target=lambda: address.append(
        module.serve_loopback(Channel(), address=("127.0.0.1", 0), lease_timeout_s=0.2)), daemon=True)
    server_thread.start()
    server_thread.join(timeout=3)
    assert not server_thread.is_alive() and address
    with socket.socket() as client:
        client.settimeout(1)
        assert client.connect_ex(address[0]) != 0


def test_console_serving_itself_is_ready_without_probing_own_health(monkeypatch):
    # 控制台自己算 /api/operations 時不回打自己的 /api/status：負載高時那一下可能超時，被誤判成「啟動中」⟹ 整頁變紅
    probes = []
    monkeypatch.setattr(sm, "_pid", lambda *a: 4242)
    monkeypatch.setattr(sm, "_unmanaged_process", lambda *a, **k: None)
    monkeypatch.setattr(sm, "_health", lambda *a: probes.append(a) or (False, "健康端點未就緒"))
    specs = {"console": ("分析控制台", [], 8801)}
    row = sm._describe("console", specs, "/tmp/root", assume_ready=("console",))
    assert row["state"] == "ready" and probes == []
    # 不在自己進程裡（例如菜單欄）照常探測，失敗仍是「啟動中」
    row = sm._describe("console", specs, "/tmp/root")
    assert row["state"] == "starting" and probes == [(8801, "console")]


def test_health_timeout_tolerates_busy_console():
    # 實測忙時 /api/status 可到 1.6 秒；門檻必須高於這個值
    assert sm.HEALTH_TIMEOUT_S >= 1.6



def _with_order_mt4_mode(monkeypatch, mode, owner="mac"):
    real = sm.config.settings

    def settings():
        st = real()
        st["execution_owner"]["FXCM-USDDemo02"] = owner
        st.setdefault("live_gateway", {}).setdefault("order_mt4", {})["mode"] = mode
        return st
    monkeypatch.setattr(sm.config, "settings", settings)


@pytest.mark.parametrize("mode", ["attached", "headless"])
def test_order_mt4_mode_controls_service_list_and_orders(monkeypatch, mode):
    _with_order_mt4_mode(monkeypatch, mode)
    headless = mode == "headless"
    assert sm.order_mt4_mode() == mode
    assert ("mt4-order-demo" in sm.service_ids()) is headless
    assert not set(sm.MAC_ORDER_SERVICES).intersection(sm.start_order())
    assert ("mt4-order-demo" in sm.stop_order()) is headless
    specs = sm.service_specs()
    assert ("mt4-order-demo" in specs) is headless
    if headless:
        assert specs["mt4-order-demo"][1][-4:] == ["fx", "live", "mt4order", "session"]
        assert specs["order-gateway"][1][-4:] == ["fx", "live", "gateway", "run"]
        assert sm.stop_order()[1:3] == ("mt4-order-demo", "order-gateway")


def test_order_mt4_mode_unknown_value_is_attached(monkeypatch):
    _with_order_mt4_mode(monkeypatch, "whatever")
    assert sm.order_mt4_mode() == "attached" and "mt4-order-demo" not in sm.service_ids()


@pytest.mark.parametrize("mode", ["attached", "headless"])
@pytest.mark.parametrize("owner", ["mac", "windows-office"])
def test_batch_never_starts_mac_order_services(monkeypatch, tmp_path, mode, owner):
    from fx.operations import lifecycle, manager_snapshot

    _with_order_mt4_mode(monkeypatch, mode, owner)
    specs = sm.service_specs()
    monkeypatch.setattr(sm, "service_specs", lambda root: dict(specs))
    monkeypatch.setattr(sm, "_describe", lambda service, *_: {"id": service, "name": service,
        "state": "ready", "detail": "online", "pid": 123})
    started = []
    monkeypatch.setattr(sm, "_start_one", lambda service, *a, **k: started.append(service) or (True, "started"))
    monkeypatch.setattr(sm, "_pid", lambda *args: 123)
    monkeypatch.setattr(sm, "_enable_manager_ui", lambda *args: True)
    monkeypatch.setattr(sm, "_close_local_quiescence", lambda *args: None)
    monkeypatch.setattr(sm, "_remote_pending", lambda *args: [])
    monkeypatch.setattr(sm, "_prepare_office_start", lambda root: (None, False))
    monkeypatch.setattr(manager_snapshot, "operations_snapshot", lambda root: {"services": []})
    monkeypatch.setattr(lifecycle, "set_armed", lambda *args: None)
    sm.manage("start", "all", tmp_path)
    assert "bridge" in started and "relay-demo" in started
    assert not set(sm.MAC_ORDER_SERVICES).intersection(started)
    if owner == "mac":
        assert sm.manage("start", "order-gateway", tmp_path)["ok"]
        assert started[-1] == "order-gateway"
    else:
        for name in sm.MAC_ORDER_SERVICES:
            assert name not in specs
            with pytest.raises(ValueError, match="windows-office"):
                sm.manage("start", name, tmp_path)


def test_quiesce_drain_seconds_env(monkeypatch):
    monkeypatch.delenv("FX_QUIESCE_DRAIN_S", raising=False)
    assert sm._quiesce_drain_seconds() == 90
    monkeypatch.setenv("FX_QUIESCE_DRAIN_S", "1800")
    assert sm._quiesce_drain_seconds() == 1800
    monkeypatch.setenv("FX_QUIESCE_DRAIN_S", "99999")
    assert sm._quiesce_drain_seconds() == 3600
    monkeypatch.setenv("FX_QUIESCE_DRAIN_S", "5")
    assert sm._quiesce_drain_seconds() == 30
    monkeypatch.setenv("FX_QUIESCE_DRAIN_S", "abc")
    assert sm._quiesce_drain_seconds() == 90


def test_request_quiesce_sends_drain_window(monkeypatch, tmp_path):
    monkeypatch.setenv("FX_QUIESCE_DRAIN_S", "1200")
    seen = {}

    def fake_api(method, path, body, timeout):
        seen.update(body=body, timeout=timeout)
        return {"ok": True, "token": body["token"]}

    monkeypatch.setattr(sm, "_http_api", fake_api)
    monkeypatch.setattr(sm, "_gate_owner_token", lambda root: None)
    monkeypatch.setattr(sm, "_managed_admission_token", lambda root: None)
    monkeypatch.setattr(sm, "_remember_admission_token", lambda *a, **k: None)
    sm._request_quiesce(["console"], tmp_path)
    assert seen["body"]["timeout_seconds"] == 1200
    assert seen["timeout"] > 1200


# ── edge-pull-office：Real03 工作站回傳 ─────────────────────────
def _edge_dir(tmp_path):
    d = tmp_path / "data" / "edge" / "windows-office"
    d.mkdir(parents=True)
    return d


def test_edge_pull_office_spec_and_registration(tmp_path):
    specs = sm.service_specs(tmp_path)
    name, command, port = specs["edge-pull-office"]
    assert name == "Real03 工作站回傳" and port is None
    assert command[-6:] == ["-m", "fx", "edge", "pull", "--host", "windows-office"]
    assert "edge-pull-office" in sm.ALL_IDS and "edge-pull-office" in sm.IDS
    wrapped = sm._managed_command("edge-pull-office", command, tmp_path)
    assert wrapped[wrapped.index("--wait-port") + 1] == str(sm.config.settings()["bridge"]["port"])   # 等 bridge 就緒
    assert wrapped[wrapped.index("--") + 1:] == command


def test_edge_pull_office_unmanaged_entry_is_exact(monkeypatch, tmp_path):
    monkeypatch.setattr(sm, "_process_cwd", lambda pid: str(tmp_path))
    py = str(tmp_path / ".venv/bin/python")
    good = f"{py} -u -m fx edge pull --host windows-office"
    assert sm._is_unmanaged_service_entry("edge-pull-office", py, good, str(tmp_path), 1)
    for bad in (f"{py} -u -m fx edge pull --host windows-mt4", f"{py} -u -m fx edge status",
                f"{py} -u -m fx edge pull", f"{py} -u -m fx bridge"):
        assert not sm._is_unmanaged_service_entry("edge-pull-office", py, bad, str(tmp_path), 1)


def test_swift_whitelist_and_ids_cover_edge_pull_office():
    root = Path(__file__).parents[1] / "apps" / "SystemManager"
    host = (root / "ServiceHost.swift").read_text(encoding="utf-8")
    main = (root / "Main.swift").read_text(encoding="utf-8")
    assert ('case "edge-pull-office":\n            return inner == [python, "-u", "-m", "fx", "edge", "pull", '
            '"--host", "windows-office"] ? command : nil') in host
    ids_line = next(line for line in main.splitlines() if "private let ids" in line)
    ids_block = main[main.index(ids_line):main.index("private var statusItem")]
    assert '"edge-pull-office"' in ids_block
    assert '"edge-pull-office":"Real03 工作站回傳"' in main


@pytest.mark.parametrize("autostart,skipped", [(False, ("edge-pull-office",)), (True, ("relay-office",))])
def test_batch_start_skips_one_side_by_autostart(monkeypatch, tmp_path, autostart, skipped):
    st = {"edge": {"pull": {"autostart": autostart}}, "bridge": {"port": 8790}}
    skipped = (*skipped, *sm.MAC_ORDER_SERVICES)
    assert sm.batch_skipped(st) == skipped
    monkeypatch.setattr(sm.config, "settings", lambda: st)
    assert sm.batch_skipped() == skipped
    started = []
    specs = {sid: (sid, ["x"], None) for sid in ("bridge", "relay-office", "edge-pull-office")}
    monkeypatch.setattr(sm, "service_specs", lambda root: specs)
    monkeypatch.setattr(sm, "_start_one", lambda svc, *a, **k: (started.append(svc), (True, "ok"))[1])
    monkeypatch.setattr(sm, "_prepare_office_start", lambda root: (None, False))
    monkeypatch.setattr(sm, "_remote_pending", lambda root: [])
    monkeypatch.setattr(sm, "_pid", lambda *a, **k: None)
    monkeypatch.setattr(sm, "_gate_owner_token", lambda root: None)
    monkeypatch.setattr(sm, "_enable_manager_ui", lambda root: True)
    monkeypatch.setattr(sm, "_action_services", lambda specs, root: [])
    monkeypatch.setattr(sm, "_deps", lambda: [])
    sm.manage("start", "all", tmp_path)
    assert started == [s for s in ("bridge", "relay-office", "edge-pull-office") if s not in skipped]
    started.clear()
    sm.manage("start", "edge-pull-office", tmp_path)           # 單獨啟動不受 autostart 影響
    assert started == ["edge-pull-office"]


def test_autostart_repo_setting_after_cutover():
    # 2026-12-13 Real03 已切到工作站執行器（用戶同意「切換」）：倉庫設定為 true，整批啟動帶回傳、跳過舊轉接。
    assert sm.edge_pull_autostart() is True
    # 設定缺失或不是布林 true 時一律視為 false（保守）
    assert sm.edge_pull_autostart({}) is False and sm.edge_pull_autostart({"edge": {"pull": {"autostart": "true"}}}) is False


@pytest.mark.parametrize("service,other,hint", [("edge-pull-office", "relay-office", "先停 Real03 行情轉接"),
                                                ("relay-office", "edge-pull-office", "先停 Real03 工作站回傳")])
def test_exclusive_services_refuse_to_start_together(monkeypatch, tmp_path, service, other, hint):
    monkeypatch.setattr(sm, "_pid", lambda svc, root=sm.ROOT: None)
    monkeypatch.setattr(sm, "_unmanaged_process", lambda *a, **k: None)
    lockdir = sm.manager_dir(tmp_path) / "services"
    lockdir.mkdir(parents=True)
    assert sm._service_runner_active(other, tmp_path) is False        # 沒有鎖檔 ⟹ 沒在跑
    holder = (lockdir / f"{other}.lock").open("a+")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)                # 模擬對方的 service_runner 持鎖
    wrote = []
    monkeypatch.setattr(sm, "_write_plist", lambda *a, **k: wrote.append(a) or tmp_path / "x.plist")
    ok, message = sm._start_one(service, {service: (service, ["x"], None)}, tmp_path)
    assert ok is False and hint in message and other in message
    assert wrote == []                                       # 拒絕發生在寫 plist 之前
    fcntl.flock(holder, fcntl.LOCK_UN); holder.close()
    assert sm._service_runner_active(other, tmp_path) is False        # 對方停了 ⟹ 不再擋


def test_home_pull_requires_a_fresh_connected_status_for_this_device(tmp_path, monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setenv("FX_EDGE_PULL_DIR", str(tmp_path))
    host = "windows-mt4"
    d = tmp_path / host
    d.mkdir()
    from datetime import datetime, timezone
    stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
    (d / "cursor.json").write_text(json.dumps({"updated_at": stamp}))
    assert sm._edge_pull_health(tmp_path, now, host=host)[0] == "waiting"
    for name, state, choice in [(host, "backoff", "waiting"), ("windows-office", "connected", "uncertain"),
                                (host, "connected", "ready")]:
        (d / "pull_status.json").write_text(json.dumps({"host": name, "state": state, "last_contact": stamp}))
        assert sm._edge_pull_health(tmp_path, now, host=host)[0] == choice


def test_home_market_relay_demo_stopped_with_alarm_reports_error(tmp_path, monkeypatch):
    specs = {"relay-demo": ("家用工作站行情回傳", [], None)}
    monkeypatch.setattr(sm, "_pid", lambda *a, **k: None)
    monkeypatch.setattr(sm, "_unmanaged_process", lambda *a, **k: None)
    monkeypatch.setattr(sm, "_loaded", lambda *a, **k: False)
    monkeypatch.setattr(sm, "_home_market_path", lambda _s: True)
    host_dir = tmp_path / "data" / "edge" / "windows-mt4"
    host_dir.mkdir(parents=True)
    alarm = host_dir / "alarm.json"
    alarm.write_text(json.dumps({"reason": "鏈接不上：游標在 seq 5，收到 seq 9"}), encoding="utf-8")

    row = sm._describe("relay-demo", specs, tmp_path, diagnostics=True)
    assert row["state"] == "error" and row["pid"] is None and "鏈接不上：游標在 seq 5" in row["detail"]

    monkeypatch.setattr(sm, "_loaded", lambda *a, **k: True)
    row_loaded = sm._describe("relay-demo", specs, tmp_path, diagnostics=False)
    assert row_loaded["state"] == "error" and "鏈接不上：游標在 seq 5" in row_loaded["detail"]

    alarm.unlink()
    assert sm._describe("relay-demo", specs, tmp_path, diagnostics=True)["state"] == "stopped"

    # 非家用純行情模式不應讀 windows-mt4/alarm.json
    alarm.write_text(json.dumps({"reason": "鏈接不上"}), encoding="utf-8")
    monkeypatch.setattr(sm, "_home_market_path", lambda _s: False)
    assert sm._describe("relay-demo", specs, tmp_path, diagnostics=True)["state"] == "stopped"


def test_edge_pull_health_states(tmp_path):
    now = 1_800_000_000.0
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    d = _edge_dir(tmp_path)
    state, detail = sm._edge_pull_health(tmp_path, now)                 # 什麼檔都沒有
    assert state == "waiting" and detail == "工作站暫時連不上，交易不受影響"
    (d / "pull_status.json").write_text(json.dumps({"last_contact": iso(now - 30)}))
    assert sm._edge_pull_health(tmp_path, now)[0] == "ready"
    (d / "pull_status.json").write_text(json.dumps({"last_contact": iso(now - 300)}))
    assert sm._edge_pull_health(tmp_path, now) == ("waiting", "工作站暫時連不上，交易不受影響")
    (d / "cursor.json").write_text(json.dumps({"seq": 5, "h": "0" * 64, "updated_at": iso(now - 10)}))
    assert sm._edge_pull_health(tmp_path, now)[0] == "ready"            # 游標剛前進也算有聯繫
    (d / "pull_status.json").write_text(json.dumps({"state": "drill_paused", "host": sm.EDGE_PULL_HOST}))
    state, detail = sm._edge_pull_health(tmp_path, now)
    assert state == "uncertain" and "演練" in detail
    (d / "alarm.json").write_text(json.dumps({"reason": "鏈接不上：游標在 seq 5，收到 seq 9"}))
    state, detail = sm._edge_pull_health(tmp_path, now)
    assert state == "error" and "鏈接不上：游標在 seq 5" in detail


@pytest.mark.parametrize("condition,expected", [
    ("active", "drill_paused"), ("overdue", "degraded"), ("resume", "uncertain"),
    ("wrong_cursor", "uncertain"), ("wrong_run", "uncertain"), ("interrupted", "uncertain"),
    ("control_error", "uncertain"), ("stale_status", "uncertain"), ("missing_host", "uncertain"), ("alarm", "error")])
def test_manager_outage_pause_needs_matching_live_drill(tmp_path, condition, expected):
    from fx.edge.outbox import iso
    from fx.edge.pull_drill import DIR

    now = 1_800_000_000.0
    paused = now - (24 * 3600 if condition == "overdue" else 3600)
    host_dir = _edge_dir(tmp_path)
    drill = host_dir / DIR
    run = drill / ("a" * 32)
    run.mkdir(parents=True)
    control = {"phase": "pause", "id": run.name, "requested_at": iso(paused - 5),
               "host": sm.EDGE_PULL_HOST, "shadow_dir": str(tmp_path), "registry": {}}
    (run / "start.json").write_text(json.dumps(control))
    if condition == "wrong_run":
        control["id"] = "b" * 32
    if condition == "resume":
        control.update(phase="resume", released_at=iso(now - 1))
    (drill / "control.json").write_text(json.dumps(control))
    cursor = {"seq": 42, "h": "b" * 64}
    (run / "paused.json").write_text(json.dumps({"at": iso(paused), **cursor}))
    if condition == "interrupted":
        (run / "interrupted.json").write_text("{}")
    if condition == "control_error":
        (drill / "control_error.json").write_text(json.dumps({"id": run.name, "at": iso(paused)}))
    if condition == "wrong_cursor":
        cursor["h"] = "c" * 64
    (host_dir / "cursor.json").write_text(json.dumps(cursor))
    (host_dir / "pull_status.json").write_text(json.dumps({
        "host": None if condition == "missing_host" else sm.EDGE_PULL_HOST, "state": "drill_paused", "outage_drill_version": 1,
        "updated_at": iso(paused - 9 if condition == "stale_status" else paused + 0.002), "cursor_seq": 42}))
    if condition == "alarm":
        (host_dir / "alarm.json").write_text(json.dumps({"reason": "鏈告警"}))
    state, detail = sm._edge_pull_health(tmp_path, now)
    assert state == expected
    if condition == "overdue":
        assert "24 小時" in detail and "恢復" in detail


@pytest.mark.parametrize("active,mode,expected", [
    ("edge-pull-office", "ready", "ready"), ("edge-pull-office", "drill_paused", "running"),
    ("relay-office", "running", "running"), ("edge-pull-office", "waiting", "degraded"),
    ("edge-pull-office", "error", "degraded"), ("edge-pull-office", "stopped", "degraded")])
def test_office_standby_and_drill_aggregation(tmp_path, monkeypatch, active, mode, expected):
    from fx.operations import manager_snapshot

    ids = ("bridge", "relay-office", "edge-pull-office")
    specs = {name: (name, [], None) for name in ids}
    def describe(name, *_):
        state = "ready" if name == "bridge" else mode if name == active else "stopped"
        return {"id": name, "name": name, "state": state, "detail": "", "pid": None if state == "stopped" else 123}

    monkeypatch.setattr(sm, "_describe", describe)
    monkeypatch.setattr(sm, "_loaded", lambda *_: False)
    result = sm._status_result(ids, specs, tmp_path)
    assert result["overall"] == expected
    manager_snapshot._attach_success_receipts(tmp_path, result["services"], {})
    standby = next(row for row in result["services"] if row["id"] == sm.EXCLUSIVE[active])
    if mode != "stopped":
        assert standby["state"] == "stopped" and standby["standby_for"] == active
        assert "備用" in standby["detail"]
    else:
        assert not standby.get("standby_for")
    if active == "edge-pull-office":
        manager_snapshot._recalculate_overall(result)
        assert result["overall"] == expected
        result["dependencies"] = [{"id": "remote-cancel", "state": "uncertain"}]
        manager_snapshot._recalculate_overall(result)
        assert result["overall"] == "degraded"
    cot = {"poll": {"state": "success"}, "sync": {"state": "success"},
           "latest_verified_release": {"report_date": "2026-12-08"},
           "schedule": {"state": "current", "events": [{"scheduled_instant_utc": "2099-01-02T18:00:00Z",
                                                         "scheduled_release_date": "2099-01-02"}]}}
    digest = manager_snapshot.present_snapshot({"services": result["services"], "cot_report": cot},
                                               root=tmp_path)["manager_digest"]
    if mode != "stopped":
        assert next(row for row in digest["services"] if row["id"] == standby["id"])["status_label"] == "備用"
    if mode == "ready":
        assert digest["level"] == "normal"
    elif mode == "drill_paused":
        assert digest["level"] == "waiting"


def test_office_conflict_and_unloaded_pull_alarm_are_visible(tmp_path, monkeypatch):
    from fx.operations import manager_snapshot

    specs = {name: (name, [], None) for name in sm.EXCLUSIVE}
    monkeypatch.setattr(sm, "_pid", lambda *_: 123)
    monkeypatch.setattr(sm, "_unmanaged_process", lambda *args, **kwargs: None)
    monkeypatch.setattr(sm, "_loaded", lambda *_: False)
    host = _edge_dir(tmp_path)
    (host / "alarm.json").write_text(json.dumps({"reason": "鏈告警"}))
    for stopped_pull in (False, True):
        if stopped_pull:
            monkeypatch.setattr(sm, "_pid", lambda service, *_: None if service == "edge-pull-office" else 123)
        result = sm._status_result(specs, specs, tmp_path)
        rows = {row["id"]: row for row in result["services"]}
        manager_snapshot._attach_success_receipts(tmp_path, result["services"], {})
        manager_snapshot._recalculate_overall(result)
        assert result["overall"] == "degraded"
        assert rows["edge-pull-office"]["state"] == "error" and "鏈告警" in rows["edge-pull-office"]["detail"]
        assert not rows["edge-pull-office"].get("standby_for")
        if not stopped_pull:
            assert rows["relay-office"]["state"] == "degraded" and "互斥" in rows["relay-office"]["detail"]


def test_describe_edge_pull_uses_health_when_process_alive(monkeypatch, tmp_path):
    monkeypatch.setattr(sm, "_pid", lambda *a, **k: 77)
    monkeypatch.setattr(sm, "_unmanaged_process", lambda *a, **k: None)
    monkeypatch.setattr(sm, "_edge_pull_health", lambda root=None, **kwargs: ("waiting", "工作站暫時連不上，交易不受影響"))
    row = sm._describe("edge-pull-office", {"edge-pull-office": ("Real03 工作站回傳", [], None)}, tmp_path)
    assert row["state"] == "waiting" and row["pid"] == 77 and "交易不受影響" in row["detail"]


@pytest.mark.parametrize("action", ["run", "probe", "halt"])
def test_gateway_rejects_workstation_owner_before_any_io(tmp_path, monkeypatch, action):
    from fx.cli import main
    from fx.live import gateway_http, order_mt4, routing
    def unexpected(*args, **kwargs):
        pytest.fail("尚未核實執行權就嘗試啟動服務")
    monkeypatch.setattr(gateway_http, "load_token", unexpected)
    monkeypatch.setattr(gateway_http, "acquire_lock", unexpected)
    monkeypatch.setattr(gateway_http, "make", unexpected)
    monkeypatch.setattr(order_mt4, "Remote", unexpected)
    with pytest.raises(SystemExit, match="windows-office"):
        main(["live", "gateway", action] + (["--reason", "test"] if action == "halt" else []))
    with pytest.raises(routing.RoutingError, match="windows-office"):
        order_mt4.run_session()
    assert not any(routing.gateway_dir().iterdir())


@pytest.mark.parametrize("owners", [None, {}, {"demo": "maC"}, {"demo": "mac", "DEMO": "windows-office"}])
def test_invalid_ownership_is_closed(owners):
    from fx.live.routing import RoutingError, require_mac_owner
    with pytest.raises(RoutingError):
        require_mac_owner({"execution_owner": owners}, "Demo")
    require_mac_owner({"execution_owner": {"Demo": "mac"}}, "DEMO")


@pytest.mark.parametrize("retired", ["order-gateway", "mt4-order-demo", "portfolio-risk"])
def test_restart_all_retires_disabled_service_without_relaunch(monkeypatch, tmp_path, retired):
    stopped, started = [], []
    monkeypatch.setattr(sm, "service_specs", lambda root: {"bridge": ("bridge", [], None)})
    monkeypatch.setattr(sm, "_loaded", lambda service, root: service == retired)
    monkeypatch.setattr(sm, "_pid", lambda *a: None)
    monkeypatch.setattr(sm, "_stop_one", lambda s, *a: (stopped.append(s) or True, "ok"))
    monkeypatch.setattr(sm, "_start_one", lambda s, *a: (started.append(s) or True, "ok"))
    monkeypatch.setattr(sm, "_close_local_quiescence", lambda root: None)
    monkeypatch.setattr(sm, "_enable_manager_ui", lambda root: True)
    monkeypatch.setattr(sm, "_action_services", lambda *a: [])
    monkeypatch.setattr(sm, "_deps", lambda: [])
    assert sm.manage("restart", "all", tmp_path)["ok"]
    assert retired in stopped and started == ["bridge"]


def test_portfolio_service_is_opt_in_and_scoped_to_checkout(monkeypatch, tmp_path):
    settings = sm.config.settings()
    monkeypatch.setattr(sm.config, "settings", lambda: settings)
    key = "portfolio-risk"
    assert key in sm.start_order() and key in sm.stop_order()
    _, command, port = sm.service_specs(tmp_path)[key]
    assert command[1:] == ["-u", "-m", "fx", "risk", "monitor"] and port is None
    monkeypatch.setattr(sm, "_process_cwd", lambda pid: tmp_path)
    for cmd, root, wanted in [
        ("python -u -m fx risk monitor", tmp_path, True),
        ("python -u -m fx risk monitor", tmp_path / "elsewhere", False),
        ("python -m fx risk status --advance", tmp_path, False),
    ]:
        assert sm._is_unmanaged_service_entry(key, "python", cmd, str(root), 101) == wanted
    settings["risk_account"]["enabled"] = False
    assert key not in sm.start_order() and key not in sm.service_specs(tmp_path)
    with pytest.raises(ValueError, match="未知服務"):
        sm.manage("start", key, tmp_path)


def test_genflow_service_command_and_unmanaged_detection(monkeypatch, tmp_path):
    python = str(tmp_path / ".venv" / "bin" / "python")
    name, command, port = sm.service_specs(tmp_path)["genflow"]
    assert name == "策略生成與收件" and port is None
    assert command == [python, "-u", "-m", "fx", "genflow", "serve"]
    wrapped = sm._managed_command("genflow", command, tmp_path)
    assert wrapped[9:] == ["--wait-host", "127.0.0.1", "--wait-port", "0", "--", *command]
    monkeypatch.setattr(sm, "_process_cwd", lambda pid: tmp_path)
    assert sm._is_unmanaged_service_entry("genflow", python, " ".join(command), str(tmp_path), 101)
    assert not sm._is_unmanaged_service_entry("genflow", python, " ".join(command), str(tmp_path / "other"), 101)
    assert not sm._is_unmanaged_service_entry("genflow", python, "python -u -m fx serve", str(tmp_path), 101)


@pytest.mark.parametrize("service,expected_grace", [("genflow", 30), ("research", 30), ("console", 8)])
def test_managed_runner_allows_genflow_to_reap_provider_on_stop(tmp_path, monkeypatch, service, expected_grace):
    spec = importlib.util.spec_from_file_location("service_runner", Path(sm.__file__).with_name("service_runner.py"))
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    waits, signals, handlers = [], [], {}

    class Child:
        pid = 101

        def poll(self):
            return 0 if waits else None

        def wait(self, timeout):
            waits.append(timeout)
            return 0

    def launch(*_args, **_kwargs):
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        return Child()

    monkeypatch.setattr(runner.signal, "signal", lambda signum, callback: handlers.update({signum: callback}))
    monkeypatch.setattr(runner.subprocess, "Popen", launch)
    monkeypatch.setattr(runner.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    assert runner.managed_main(["--managed", "--service", service, "--lock-file", str(tmp_path / "lock"),
                                "--state-file", str(tmp_path / "state.json"), "--", "fixture"]) == 0
    assert signals == [(Child.pid, signal.SIGTERM)] and waits == [expected_grace]


@pytest.mark.parametrize("pid,state,expected", [
    (None, "missing", "stopped"), (None, "stopped", "stopped"), (15, "missing", "starting"),
    (15, "running", "ready"), (15, "stale", "stale"), (15, "unavailable", "unavailable"),
    (None, "running", "unmanaged"),
])
def test_genflow_health_requires_managed_owner_and_current_snapshot(tmp_path, monkeypatch, pid, state, expected):
    from fx.genflow import service

    def status(root):
        assert root == tmp_path / "strategies"
        return {"available": state == "running", "state": state, "detail": state, "running": 2, "queued": 3}

    monkeypatch.setattr(sm, "_pid", lambda *args: pid)
    monkeypatch.setattr(sm, "_unmanaged_process", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "service_status", status)
    specs = {"genflow": ("策略生成與收件", [], None)}
    row = sm._describe("genflow", specs, tmp_path)
    assert row["state"] == expected
    if expected == "ready":
        assert row["detail"] == "執行中 2 項，排隊中 3 項"
    elif expected in ("stale", "unavailable"):
        monkeypatch.setattr(sm, "_write_plist", lambda *args: pytest.fail("start would replace a live genflow job"))
        assert sm._start_one("genflow", specs, tmp_path) == (False, state)


@pytest.mark.parametrize("pid,current,unmanaged,taken_over", [
    (None, False, None, False), (None, True, None, False), (15, False, None, False),
    (15, True, "未受管理", False), (15, True, None, True),
])
def test_offline_drain_preserves_legacy_generation_guard_until_handover(
        tmp_path, monkeypatch, pid, current, unmanaged, taken_over):
    from fx.genflow import service

    monkeypatch.setattr(sm, "_pid", lambda *args: pid)
    monkeypatch.setattr(sm, "_unmanaged_process", lambda *args, **kwargs: unmanaged)
    monkeypatch.setattr(service, "service_status", lambda *_: {
        "available": current, "state": "running" if current else "stale", "detail": "測試", "running": 1, "queued": 0})
    plan = tmp_path / ".cache/inbox/轉換計劃.json"
    plan.parent.mkdir(parents=True)
    plan.write_text(json.dumps({"active": {"state": "running"}}))
    strategy = tmp_path / "strategies/sample/流程狀態.json"
    strategy.parent.mkdir(parents=True)
    strategy.write_text(json.dumps({"state": "running"}))
    reason = sm._offline_quiescence_blocker(tmp_path)
    assert (reason is None) if taken_over else "收件計劃" in reason
    plan.unlink()
    reason = sm._offline_quiescence_blocker(tmp_path)
    assert (reason is None) if taken_over else "生成流程" in reason
    screen = tmp_path / "runs/_screen/jobs.json"
    screen.parent.mkdir(parents=True)
    screen.write_text(json.dumps({"schema": 1, "jobs": [{"state": "running"}]}))
    assert "篩選佇列" in sm._offline_quiescence_blocker(tmp_path)


@pytest.mark.parametrize("action", ["stop", "restart"])
def test_single_genflow_control_works_with_console_offline(monkeypatch, tmp_path, action):
    calls = []
    monkeypatch.setattr(sm, "service_specs", lambda root: {"genflow": ("策略生成與收件", [], None)})
    monkeypatch.setattr(sm, "_pid", lambda *args: None)
    monkeypatch.setattr(sm, "_loaded", lambda *args: False)
    monkeypatch.setattr(sm, "_action_services", lambda *args: [])
    monkeypatch.setattr(sm, "_deps", lambda: [])
    monkeypatch.setattr(sm, "_http_api", lambda *a, **kw: pytest.fail("genflow control attempted to reach the console"))
    monkeypatch.setattr(sm, "_stop_one", lambda service, *args: (calls.append(("stop", service)) or True, "stopped"))
    monkeypatch.setattr(sm, "_start_one", lambda service, *args: (calls.append(("start", service)) or True, "started"))
    assert sm.manage(action, "genflow", tmp_path)["ok"]
    assert calls == ([("stop", "genflow"), ("start", "genflow")] if action == "restart" else [("stop", "genflow")])


def test_portfolio_receipt_does_not_report_live_pid_as_success(tmp_path, monkeypatch):
    from fx.operations import manager_snapshot
    from fx.risk import service
    settings = {"risk_account": {"enabled": True, "database": str(tmp_path / "sample.sqlite3")}}
    monkeypatch.setattr(manager_snapshot, "system_settings", lambda: settings)
    row = {"id": "portfolio-risk", "state": "ready", "pid": 15}
    manager_snapshot._attach_success_receipts(tmp_path, [row], {})
    assert row["state"] == "degraded" and row["error_summary"] == service.OFFLINE
    assert row["last_success_utc"] is None
    observed = "2026-12-15T05:01:00+00:00"
    monkeypatch.setattr(service.PortfolioClient, "snapshot", {"observed_at": observed, "error": None})
    row = {"id": "portfolio-risk", "state": "ready", "pid": 15}
    manager_snapshot._attach_success_receipts(tmp_path, [row], {})
    assert row["state"] == "ready" and row["last_success_utc"] == observed


def test_research_service_identity_and_start_order(tmp_path, monkeypatch):
    from fx.web import research_service
    specs = sm.service_specs(tmp_path)
    assert specs["research"][1][-3:] == ["fx", "research", "serve"]
    order = sm._ALL_START_ORDER
    assert order.index("genflow") < order.index("research") < order.index("shadow") < order.index("console")
    monkeypatch.setattr(research_service, "snapshot", lambda *_: {
        "available": True, "manager_pid": 1234, "active": [], "listing": {"summary": {"queued": 2}}})
    assert sm._research_health(tmp_path, 1234, None)[0] == "ready"
    assert sm._research_health(tmp_path, 1235, None)[0] == "unmanaged"


@pytest.mark.parametrize("scenario", ["drained", "busy", "remote", "stale", "foreign", "legacy", "unpaused"])
def test_research_stop_checks_new_snapshot_and_releases_own_gate(tmp_path, monkeypatch, scenario):
    from fx.operations.admission import AdmissionGate
    from fx.web import research_service
    shared = AdmissionGate(sm._operations_root(tmp_path))
    gate = AdmissionGate(shared.root / "research")
    stopped = []
    monkeypatch.setattr(sm, "_pid", lambda *_: 1234)
    monkeypatch.setattr(sm, "_quiesce_drain_seconds", lambda: .05)
    monkeypatch.setattr(sm, "_remote_pending", lambda *_: [1] if scenario == "remote" else [])

    def observe(_):
        assert shared.is_open() and not gate.is_open()
        view = {"available": True, "manager_pid": 1235 if scenario == "foreign" else 1234,
                "active": [{}] if scenario == "busy" else [],
                "updated_at": 0 if scenario == "stale" else time.time() + .01}
        if scenario != "legacy":
            view["research_paused"] = scenario != "unpaused"
        return view

    def stop(*args, **kwargs):
        assert not gate.is_open()
        stopped.append(args[0])
        return True, "done"

    monkeypatch.setattr(research_service, "snapshot", observe)
    monkeypatch.setattr(sm, "_stop_process", stop)
    with shared.work_lease("shadow-tick:fixture"):
        assert sm._stop_one("research", {}, tmp_path)[0] is (scenario == "drained")
    assert stopped == (["research"] if scenario == "drained" else [])
    assert gate.is_open() and shared.is_open()


def test_interrupted_research_stop_persists_owner_before_closing_and_recovers(tmp_path, monkeypatch):
    from fx.operations.admission import AdmissionGate
    from fx.web import research_service

    gate = AdmissionGate(sm._operations_root(tmp_path) / "research")
    receipt_file = sm.manager_dir(tmp_path) / "services" / "research-admission-owner.json"
    real_close = AdmissionGate.close
    tokens = []
    def observe_close(instance, token, **kwargs):
        assert receipt_file.is_file()
        receipt = json.loads(receipt_file.read_bytes())
        assert receipt and receipt["token"] == token and receipt["scope"] == "research"
        tokens.append(token)
        return real_close(instance, token, **kwargs)
    monkeypatch.setattr(AdmissionGate, "close", observe_close)
    monkeypatch.setattr(sm, "_pid", lambda *_: 1234)
    monkeypatch.setattr(sm, "_remote_pending", lambda *_: [])
    monkeypatch.setattr(research_service, "snapshot", lambda _: {
        "available": True, "manager_pid": 1234, "research_paused": True, "active": [], "updated_at": time.time() + .01})
    monkeypatch.setattr(sm, "_stop_process", lambda *_a, **_k: (True, "done"))
    # Leave the same durable state as an abrupt manager exit before its finally block.
    def interrupt_release(*_):
        raise OSError("interrupted")
    with monkeypatch.context() as crash:
        crash.setattr(AdmissionGate, "release", interrupt_release)
        assert not sm._stop_one("research", {}, tmp_path)[0]
    assert tokens and gate.owner_token() == tokens[0]
    assert sm._stop_one("research", {}, tmp_path)[0]
    assert tokens == [tokens[0], tokens[0]]
    assert gate.is_open() and not receipt_file.exists()


@pytest.mark.parametrize("research_pid", [None, 1234])
@pytest.mark.parametrize("scope", ["shadow", "research"])
def test_standalone_research_stop_preserves_other_maintenance(tmp_path, monkeypatch, research_pid, scope):
    from fx.operations.admission import AdmissionGate
    from fx.web import research_service
    root = sm._operations_root(tmp_path)
    gate = AdmissionGate(root / "research" if scope == "research" else root)
    token = "another-maintenance-owner"
    gate.close(token)
    saved = "superseded-research-stop" if scope == "research" else token
    sm._remember_admission_token(tmp_path, saved, scope)
    monkeypatch.setattr(sm, "_pid", lambda *_: research_pid)
    monkeypatch.setattr(research_service, "snapshot", lambda _: {
        "available": True, "manager_pid": research_pid, "active": [], "updated_at": time.time() + .01})
    monkeypatch.setattr(sm, "_stop_process", lambda *_a, **_k: pytest.fail("foreign maintenance"))
    assert not sm._stop_one("research", {}, tmp_path)[0]
    assert gate.owner_token() == token
    assert sm._managed_admission_receipt(tmp_path, scope=scope)["token"] == saved


@pytest.mark.parametrize(("action", "target"), [("start", "research"), ("stop", "research"),
                                               ("restart", "research"), ("start", "all")])
def test_research_retries_after_bootout_and_releases_only_its_own_gate(tmp_path, monkeypatch, action, target):
    from fx.operations.admission import AdmissionGate
    gate = AdmissionGate(sm._operations_root(tmp_path) / "research")
    token = "interrupted-research-stop"
    sm._remember_admission_token(tmp_path, token, "research")
    gate.close(token)
    monkeypatch.setattr(sm, "service_specs", lambda root: {"research": ("research", [], None)})
    monkeypatch.setattr(sm, "_pid", lambda *_: None)
    monkeypatch.setattr(sm, "_loaded", lambda *_: False)
    monkeypatch.setattr(sm, "_action_services", lambda *_: [])
    monkeypatch.setattr(sm, "_deps", lambda: [])
    monkeypatch.setattr(sm, "_enable_manager_ui", lambda *_: True)
    calls = []
    monkeypatch.setattr(sm, "_stop_process", lambda *_a, **_k: (calls.append("stop") or True, "stopped"))
    monkeypatch.setattr(sm, "_start_one", lambda *_: (calls.append("start") or True, "ready"))
    assert sm.manage(action, target, tmp_path)["ok"]
    assert calls == (["stop", "start"] if action == "restart" else [action])
    assert gate.is_open()


def test_research_joins_owned_global_stop_without_requiring_local_pause_ack(tmp_path, monkeypatch):
    from fx.operations import lifecycle
    from fx.operations.admission import AdmissionGate
    from fx.web import research_service
    shared = AdmissionGate(sm._operations_root(tmp_path))
    local = AdmissionGate(shared.root / "research")
    saved = "previous-standalone-research-stop"
    sm._remember_admission_token(tmp_path, saved, "research")
    local.close(saved)
    monkeypatch.setattr(sm, "service_specs", lambda root: {"research": ("research", [], None)})
    monkeypatch.setattr(sm, "_loaded", lambda *_: False)
    monkeypatch.setattr(sm, "_pid", lambda service, *_: 1234 if service == "research" else None)
    monkeypatch.setattr(sm, "_offline_quiescence_blocker", lambda *_: None)
    monkeypatch.setattr(sm, "_action_services", lambda *_: [])
    monkeypatch.setattr(sm, "_deps", lambda: [])
    monkeypatch.setattr(lifecycle, "mark_clean", lambda *_: None)
    monkeypatch.setattr(research_service, "snapshot", lambda _: {
        "available": True, "manager_pid": 1234, "active": [], "updated_at": time.time() + .01})
    stopped = []
    def stop(service, *_a, **_k):
        assert local.is_open()
        assert shared.owner_token() == sm._managed_admission_receipt(tmp_path)["token"]
        stopped.append(service)
        return True, "stopped"
    monkeypatch.setattr(sm, "_stop_process", stop)
    assert sm.manage("stop", "all", tmp_path)["ok"]
    assert stopped == ["research"] and shared.is_open()
    assert sm._managed_admission_receipt(tmp_path, scope="research") is None


def test_blocked_start_all_keeps_pending_research_stop(tmp_path, monkeypatch):
    from fx.operations.admission import AdmissionGate
    gate = AdmissionGate(sm._operations_root(tmp_path) / "research")
    token = "interrupted-local-research-stop"
    sm._remember_admission_token(tmp_path, token, "research")
    gate.close(token)
    monkeypatch.setattr(sm, "service_specs", lambda root: {"research": ("research", [], None)})
    monkeypatch.setattr(sm, "_remote_pending", lambda *_: [{"reason": "unconfirmed"}])
    monkeypatch.setattr(sm, "_action_services", lambda *_: [])
    monkeypatch.setattr(sm, "_deps", lambda: [])
    assert not sm.manage("start", "all", tmp_path)["ok"]
    assert gate.owner_token() == token
    assert sm._managed_admission_receipt(tmp_path) is None
    assert sm._managed_admission_receipt(tmp_path, scope="research")["token"] == token


def test_only_live_owner_can_explain_a_running_remote_entry(tmp_path, monkeypatch):
    from fx.web import optimize_remote as remote
    path = tmp_path / ".cache/service-manager/remote-cancel-uncertain.json"
    monkeypatch.setattr(remote, "_CANCEL_DIAGNOSTIC", path)
    row = {"job_dir": "synthetic", "reason": "worker_running", "host_id": "fake", "tag": "test"}
    lease = remote._attempt_lock_path(row["job_dir"])
    lease.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pending": [row]}))
    with lease.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert not sm._remote_pending(tmp_path)
    assert sm._remote_pending(tmp_path) == [row]
