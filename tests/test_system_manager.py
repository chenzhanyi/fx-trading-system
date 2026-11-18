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

SPEC = importlib.util.spec_from_file_location("system_manager", Path(__file__).parents[1] / "scripts/system_manager.py")
sm = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sm)


def test_label_is_unique_to_checkout(tmp_path):
    assert sm.label_for("bridge", tmp_path) != sm.label_for("bridge", tmp_path / "other")
    assert sm.label_for("relay-office", tmp_path).endswith("relay_office")


def test_service_spec_has_five_managed_services():
    specs = sm.service_specs()
    assert set(specs) == set(sm.IDS)
    assert specs["console"][1][-2:] == ["fx", "serve"]
    assert specs["bridge"][1][-2:] == ["fx", "bridge"]
    assert specs["shadow"][1][-3:] == ["fx", "shadow", "run"]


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
    class Connected:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
    def connect(address, timeout):
        calls.append((address, timeout))
        return Connected()
    monkeypatch.setattr(sm.socket, "create_connection", connect)
    result = sm._deps()
    assert calls == [(('100.86.44.110', 22), 1)]
    assert result[0]["state"] == "available"
    assert "SSH 認證" in result[0]["detail"]


def test_start_order_and_stop_order_contract():
    assert sm.START_ORDER == ("bridge", "relay-demo", "relay-office", "shadow", "console")
    assert sm.STOP_ORDER[0] == "console" and sm.STOP_ORDER[-1] == "bridge"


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
        assert sm.manage("status", "bridge", tmp_path)["busy"]["state"] == "idle"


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


def test_stop_pending_does_not_hide_local_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(sm, "service_specs", lambda root: {"console": ("console", [], 8801)})
    monkeypatch.setattr(sm, "_stop_one", lambda *args: (False, "still running"))
    monkeypatch.setattr(sm, "_describe", lambda *args: {"id": "console", "name": "console", "state": "starting", "detail": "", "pid": 99})
    path = tmp_path / ".cache/service-manager/remote-cancel-uncertain.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pending": [{"host_id": "windows-office"}]}))
    result = sm.manage("stop", "console", tmp_path)
    assert not result["ok"]
    assert "停止失敗" in result["message"] and "本機服務已停止" not in result["message"]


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


def test_demo_uses_market_only_ssh_relay_and_office_uses_reverse_forward():
    specs = sm.service_specs()
    demo = specs["relay-demo"][1]
    assert demo[1].endswith("service_runner.py") and "--heartbeat-stdin" not in demo
    assert "bridge_ssh_relay.py" in demo[-2] and demo[-1] == "windows-mt4"
    assert "-R" not in demo and "-L" not in demo
    office = specs["relay-office"][1]
    office_ssh = office[office.index("--") + 1:]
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
