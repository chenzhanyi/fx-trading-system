from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from fx.operations.office_relay import OfficeRelayConfig, office_relay_config


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "scripts" / "service_runner.py"
spec = importlib.util.spec_from_file_location("service_runner_under_test", RUNNER_PATH)
runner = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(runner)


def config() -> OfficeRelayConfig:
    return OfficeRelayConfig(
        endpoint="office-user@100.64.1.2", ssh_port=2222,
        identity_file="/private/tmp/id_ed25519", known_hosts_file="/private/tmp/known_hosts",
        connect_timeout_s=9, bridge_port=8791, wait_host="127.0.0.1", host_key_alias="office-node",
    )


def test_runner_requires_exact_full_argv_and_wait_settings():
    cfg = config()
    argv = cfg.argv()
    baseline = cfg.baseline_argv()
    assert runner._office_command_matches(argv, "127.0.0.1", 8791, cfg)
    assert runner._office_command_matches(baseline, "127.0.0.1", 8791, cfg)
    assert baseline == [
        "/usr/bin/ssh", "-T", "-p", "2222", "-o", "StrictHostKeyChecking=yes",
        "-o", "UserKnownHostsFile=/private/tmp/known_hosts", "-o", "GlobalKnownHostsFile=none",
        "-o", "HostKeyAlias=office-node", "-o", "IdentitiesOnly=yes", "-o",
        "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no", "-o",
        "ForwardAgent=no", "-o", "RequestTTY=no", "-o", "ConnectTimeout=9", "-o",
        "ServerAliveInterval=5", "-o", "ConnectionAttempts=1", "-i", "/private/tmp/id_ed25519",
        "-o", "BatchMode=yes", "-N", "-R", "127.0.0.1:80:127.0.0.1:8791", "-o",
        "ExitOnForwardFailure=yes", "-o", "ServerAliveCountMax=2", "office-user@100.64.1.2",
    ]

    for changed in (
        ["/tmp/ssh", *argv[1:]],
        [*argv, "-v"],
        [*argv[:4], "-p", "22", *argv[6:]],
        [*argv[:argv.index("-R")], "-R", "127.0.0.1:80:127.0.0.1:8790", *argv[argv.index("-R") + 2:]],
    ):
        assert not runner._office_command_matches(changed, "127.0.0.1", 8791, cfg)
    assert not runner._office_command_matches(argv, "0.0.0.0", 8791, cfg)
    assert not runner._office_command_matches(argv, "127.0.0.1", 8790, cfg)

    reordered = argv.copy()
    reordered[7], reordered[8] = reordered[8], reordered[7]
    assert sorted(reordered) == sorted(argv)
    assert not runner._office_command_matches(reordered, "127.0.0.1", 8791, cfg)


def test_relay_paths_with_spaces_remain_single_argv_elements_and_unsafe_paths_fail():
    cfg = OfficeRelayConfig(
        endpoint="office-user@100.64.1.2", ssh_port=2222,
        identity_file="/nonexistent/Office Keys/fixture",
        known_hosts_file="/nonexistent/Office Keys/known hosts",
        connect_timeout_s=9, bridge_port=8791, wait_host="127.0.0.1",
    )
    for command in (cfg.argv(), cfg.baseline_argv()):
        assert command[command.index("-i") + 1] == "/nonexistent/Office Keys/fixture"
        assert "UserKnownHostsFile=/nonexistent/Office Keys/known hosts" in command
        assert runner._office_command_matches(command, "127.0.0.1", 8791, cfg)
    for invalid in ("relative/key", "-option", "/tmp/key\nextra", "/tmp/key\x00extra"):
        bad = OfficeRelayConfig(
            endpoint=cfg.endpoint, ssh_port=cfg.ssh_port, identity_file=invalid,
            known_hosts_file=cfg.known_hosts_file, connect_timeout_s=cfg.connect_timeout_s,
            bridge_port=cfg.bridge_port, wait_host=cfg.wait_host,
        )
        with pytest.raises(ValueError, match="絕對路徑"):
            bad.argv()


def test_managed_runner_rejects_bad_argv_and_executes_only_canonical(monkeypatch, tmp_path):
    cfg = config()
    monkeypatch.setattr("fx.operations.office_relay.office_relay_config", lambda: cfg)
    calls = []

    class FinishedProcess:
        pid = 4242
        def poll(self): return 0
        def wait(self): return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda command, **kwargs: (calls.append(command) or FinishedProcess()))
    monkeypatch.setattr(runner.fcntl, "flock", lambda *_args: None)
    monkeypatch.setattr(runner, "_atomic_json", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "_wait_for_port", lambda *_args, **_kwargs: True)

    base = ["--managed", "--service", "relay-office", "--lock-file", str(tmp_path / "relay.lock"),
            "--state-file", str(tmp_path / "relay.json"), "--wait-host", "127.0.0.1",
            "--wait-port", "8791", "--", *cfg.baseline_argv()]
    invalid = base.copy()
    invalid[-1] = "-v"
    assert runner.managed_main(invalid) == 78
    assert calls == []

    ppid_values = iter((123, 123, 456))
    monkeypatch.setattr(runner.os, "getppid", lambda: next(ppid_values, 456))
    monkeypatch.setattr(runner.time, "sleep", lambda _seconds: None)
    assert runner.managed_main(base) == 0
    assert calls == [cfg.argv()]


def test_trusted_config_preserves_settings_and_builds_fixed_policy(monkeypatch, tmp_path):
    identity = tmp_path / "identity"
    known = tmp_path / "known_hosts"
    host = SimpleNamespace(
        enabled=True, destination="office-user@100.64.1.2", port=2201,
        identity_file=identity, known_hosts_file=known,
        connect_timeout_s=11, host_key_alias="office-node",
    )
    monkeypatch.setattr("fx.shadow.hosts.load_hosts", lambda settings: {"windows-office": host})

    cfg = office_relay_config({"bridge": {"port": 8812, "bind": "127.0.0.1"}})
    argv = cfg.argv()
    assert argv[0:4] == ["/usr/bin/ssh", "-F", "/dev/null", "-T"]
    assert "-p" in argv and argv[argv.index("-p") + 1] == "2201"
    assert "UserKnownHostsFile=" + str(known.resolve()) in argv
    assert argv[argv.index("-i") + 1] == str(identity.resolve())
    assert "HostKeyAlias=office-node" in argv
    assert "127.0.0.1:80:127.0.0.1:8812" in argv
    assert argv[-1] == "office-user@100.64.1.2"


def test_disabled_or_missing_office_host_is_rejected(monkeypatch):
    monkeypatch.setattr("fx.shadow.hosts.load_hosts", lambda settings: {})
    with pytest.raises(ValueError, match="未啟用"):
        office_relay_config({})
    monkeypatch.setattr(
        "fx.shadow.hosts.load_hosts",
        lambda settings: {"windows-office": SimpleNamespace(enabled=False)},
    )
    with pytest.raises(ValueError, match="未啟用"):
        office_relay_config({})


def test_trusted_config_rejects_raw_option_like_file_paths():
    host = {
        "host": "100.64.1.2", "user": "office-user", "identity_file": "-relative/key",
        "known_hosts_file": "/tmp/known hosts", "enabled": True,
    }
    with pytest.raises(ValueError, match="identity_file"):
        office_relay_config({"shadow": {"workers": {"windows-office": host}}})
    host["identity_file"] = "/tmp/key"
    host["known_hosts_file"] = "-oProxyCommand=bad"
    with pytest.raises(ValueError, match="known_hosts_file"):
        office_relay_config({"shadow": {"workers": {"windows-office": host}}})


def test_trusted_config_preserves_spaced_path_settings_as_single_arguments():
    identity = "/nonexistent/Office Keys/fixture"
    known = "/nonexistent/Office Keys/known hosts"
    settings = {
        "bridge": {"port": 8812, "bind": "127.0.0.1"},
        "shadow": {"workers": {"windows-office": {
            "host": "100.64.1.2", "user": "office-user", "port": 2201,
            "identity_file": identity, "known_hosts_file": known,
            "connect_timeout_s": 11, "host_key_alias": "office-node", "enabled": True,
        }}},
    }
    cfg = office_relay_config(settings)
    argv = cfg.argv()
    assert argv[argv.index("-i") + 1] == identity
    assert argv.count(identity) == 1
    assert "UserKnownHostsFile=" + known in argv


def test_isolated_runner_config_handoff_is_offline():
    # Build under pytest's own temporary directory, never inside the checkout.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="office-relay-fixture-") as temporary:
        fixture_root = Path(temporary)
        shutil.copytree(ROOT / "src" / "fx", fixture_root / "src" / "fx")
        (fixture_root / "scripts").mkdir()
        shutil.copy2(RUNNER_PATH, fixture_root / "scripts" / "service_runner.py")
        (fixture_root / "config").mkdir()
        (fixture_root / "identity").write_text("fixture key path only\n", encoding="utf-8")
        (fixture_root / "known_hosts").write_text("fixture known-host path\n", encoding="utf-8")
        (fixture_root / "config" / "settings.yaml").write_text(
            "bridge:\n  bind: 127.0.0.1\n  port: 8790\n"
            "shadow:\n  workers:\n    windows-office:\n"
            "      host: 100.64.1.2\n      user: office-user\n"
            f"      identity_file: {fixture_root / 'identity'}\n"
            f"      known_hosts_file: {fixture_root / 'known_hosts'}\n"
            "      enabled: true\n      port: 2222\n      host_key_alias: office-fixture\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, "-I", str(fixture_root / "scripts" / "service_runner.py"),
             "--managed", "--print-office-relay-config"],
            cwd=fixture_root, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert set(payload) == {
            "endpoint", "ssh_port", "identity_file", "known_hosts_file",
            "connect_timeout_s", "bridge_port", "wait_host", "host_key_alias",
        }
        assert payload["endpoint"] == "office-user@100.64.1.2"
        assert payload["identity_file"] == str((fixture_root / "identity").resolve())
