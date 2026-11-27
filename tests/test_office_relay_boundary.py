from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from fx.operations.office_relay import (
    OfficeRelayConfig, office_relay_config, office_relay_record_path,
    resolve_office_relay_config, write_office_relay_record,
)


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


def test_unresolved_environment_path_recovers_only_typed_slot(monkeypatch, tmp_path, capsys):
    import os
    from fx.operations.office_relay import canonical_office_argv
    import yaml
    from fx.shadow.hosts import load_hosts

    raw_path = "${H4_FIXTURE_DIR}/identity"
    settings = yaml.safe_load(
        "bridge:\n  port: 8791\n  bind: 127.0.0.1\n"
        "shadow:\n  workers:\n    windows-office:\n"
        "      host: 100.64.1.2\n      user: office-user\n"
        f"      identity_file: {raw_path}\n"
        f"      known_hosts_file: {json.dumps(str(tmp_path / 'known_hosts'))}\n"
        "      enabled: true\n      port: 2222\n")

    monkeypatch.setattr("fx.shadow.hosts.shutil.which", lambda _name: "/usr/bin/ssh")
    # Recreate the 7388ae5 generator environment and argv from Host's original
    # batch command shape without contacting ssh or a network.
    monkeypatch.setenv("H4_FIXTURE_DIR", "/nonexistent/Office Keys")
    generated_cfg = office_relay_config(settings)
    record_path = office_relay_record_path(tmp_path)
    write_office_relay_record(record_path, generated_cfg)
    legacy_host = load_hosts(settings)["windows-office"]
    legacy = legacy_host._base_command(batch=True)
    clear_index = legacy.index("ClearAllForwardings=yes") - 1
    del legacy[clear_index:clear_index + 2]
    endpoint = legacy.pop()
    legacy.extend(["-N", "-R", "127.0.0.1:80:127.0.0.1:8791", "-o",
                   "ExitOnForwardFailure=yes", "-o", "ServerAliveCountMax=2", endpoint])

    monkeypatch.delenv("H4_FIXTURE_DIR")
    cfg = office_relay_config(settings)
    assert cfg.unresolved_paths == ("identity_file",)
    assert "unresolved_paths" in cfg.as_json_dict()
    trusted_cfg = resolve_office_relay_config(cfg, record_path)
    assert trusted_cfg.identity_file == "/nonexistent/Office Keys/identity"

    # This is the absolute identity path emitted by the 7388ae5 plist
    # generator when H4_FIXTURE_DIR was set to this spaced directory.
    supplied_identity = "/nonexistent/Office Keys/identity"
    assert legacy[legacy.index("-i") + 1] == supplied_identity
    expected_legacy = cfg.baseline_argv()
    expected_legacy[expected_legacy.index("-i") + 1] = supplied_identity
    assert legacy == expected_legacy
    for shaped in (trusted_cfg.argv(), legacy):
        assert canonical_office_argv(shaped, trusted_cfg) == trusted_cfg.argv()
        assert runner._office_command_matches(shaped, cfg.wait_host, cfg.bridge_port, trusted_cfg)

    calls = []
    class FinishedProcess:
        pid = 4242
        def poll(self): return 0
        def wait(self): return 0
    monkeypatch.setattr("fx.data.config.settings", lambda: settings)
    monkeypatch.setattr("fx.operations.office_relay.office_relay_record_path", lambda: record_path)
    monkeypatch.setattr(runner.subprocess, "Popen", lambda command, **kwargs: (calls.append(command) or FinishedProcess()))
    monkeypatch.setattr(runner.fcntl, "flock", lambda *_args: None)
    monkeypatch.setattr(runner, "_atomic_json", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "_wait_for_port", lambda *_args, **_kwargs: True)
    ppid_values = iter((123, 123, 456, 123, 123, 456))
    monkeypatch.setattr(runner.os, "getppid", lambda: next(ppid_values, 456))
    def managed_args(submitted):
        return ["--managed", "--service", "relay-office", "--lock-file",
                str(tmp_path / "relay.lock"), "--state-file", str(tmp_path / "state.json"),
                "--wait-host", cfg.wait_host, "--wait-port", str(cfg.bridge_port), "--", *submitted]

    for submitted in (legacy.copy(), trusted_cfg.argv()):
        assert runner.managed_main(managed_args(submitted)) == 0
    assert calls == [trusted_cfg.argv()] * 2

    record_path.unlink()
    assert runner.managed_main(managed_args(trusted_cfg.argv())) == 78
    assert "重新安裝" in capsys.readouterr().err
    write_office_relay_record(record_path, generated_cfg)
    record_path.write_text("damaged receipt", encoding="utf-8")
    assert runner.managed_main(managed_args(trusted_cfg.argv())) == 78
    assert "重新安裝" in capsys.readouterr().err
    write_office_relay_record(record_path, generated_cfg)

    canonical = trusted_cfg.baseline_argv()
    for rejected in (
        [*canonical, "-v"],
        ["/tmp/replaced-ssh", *canonical[1:]],
        [*canonical[:2], canonical[3], canonical[2], *canonical[4:]],
        [*canonical[:canonical.index("-i") + 1], "-oProxyCommand=bad", *canonical[canonical.index("-i") + 2:]],
    ):
        assert runner.managed_main(managed_args(rejected)) == 78
    assert len(calls) == 2

    replaced_identity = canonical.copy()
    replaced_identity[replaced_identity.index("-i") + 1] = "/another/valid/identity"
    replaced_known = canonical.copy()
    known_index = next(i for i, value in enumerate(replaced_known) if value.startswith("UserKnownHostsFile="))
    replaced_known[known_index] = "UserKnownHostsFile=/another/valid/known_hosts"
    for rejected in (replaced_identity, replaced_known):
        assert runner.managed_main(managed_args(rejected)) == 78
    assert len(calls) == 2

    # A second unresolved slot is resolved only from the receipt generated
    # while both variables were present in the settings snapshot.
    monkeypatch.setitem(settings["shadow"]["workers"]["windows-office"],
                        "known_hosts_file", "${H4_KNOWN_HOSTS}/known_hosts")
    monkeypatch.setenv("H4_FIXTURE_DIR", "/nonexistent/Office Keys")
    monkeypatch.setenv("H4_KNOWN_HOSTS", "/nonexistent/Office Keys")
    generated_both = office_relay_config(settings)
    write_office_relay_record(record_path, generated_both)
    monkeypatch.delenv("H4_FIXTURE_DIR")
    monkeypatch.delenv("H4_KNOWN_HOSTS", raising=False)
    cfg_hosts = office_relay_config(settings)
    assert cfg_hosts.unresolved_paths == ("identity_file", "known_hosts_file")
    legacy = cfg_hosts.baseline_argv()
    legacy[legacy.index("-i") + 1] = generated_both.identity_file
    known_arg = next(i for i, value in enumerate(legacy)
                     if value.startswith("UserKnownHostsFile="))
    legacy[known_arg] = "UserKnownHostsFile=" + generated_both.known_hosts_file
    assert runner._office_command_matches(legacy, cfg_hosts.wait_host,
                                          cfg_hosts.bridge_port, cfg_hosts, record_path)
    mutated_identity = legacy.copy()
    mutated_identity[mutated_identity.index("-i") + 1] = "/another/valid/identity"
    assert not runner._office_command_matches(mutated_identity, cfg_hosts.wait_host,
                                              cfg_hosts.bridge_port, cfg_hosts, record_path)
    mutated_known = legacy.copy()
    mutated_known[known_arg] = "UserKnownHostsFile=/another/valid/known_hosts"
    assert not runner._office_command_matches(mutated_known, cfg_hosts.wait_host,
                                              cfg_hosts.bridge_port, cfg_hosts, record_path)
    mutated_known[known_arg] = "UserKnownHostsFile=-oProxyCommand=bad"
    assert not runner._office_command_matches(mutated_known, cfg_hosts.wait_host,
                                              cfg_hosts.bridge_port, cfg_hosts, record_path)


def test_missing_env_inside_tilde_user_path_uses_typed_fallback(monkeypatch, tmp_path):
    import getpass
    from fx.operations.office_relay import canonical_office_argv

    monkeypatch.setattr("fx.shadow.hosts.shutil.which", lambda _name: "/usr/bin/ssh")
    settings = {
        "bridge": {"port": 8790, "bind": "127.0.0.1"},
        "shadow": {"workers": {"windows-office": {
            "host": "100.64.1.2", "user": "office-user", "enabled": True,
            "identity_file": "~${H4_FIXTURE_DIR}/identity",
            "known_hosts_file": "/nonexistent/known_hosts",
        }}},
    }
    monkeypatch.setenv("H4_FIXTURE_DIR", getpass.getuser())
    generated = office_relay_config(settings)
    expected_path = str(Path.home() / "identity")
    assert generated.identity_file == expected_path
    command = generated.baseline_argv()
    record = tmp_path / "office-relay-paths.json"
    write_office_relay_record(record, generated)

    monkeypatch.delenv("H4_FIXTURE_DIR")
    with pytest.raises(RuntimeError):
        office_relay_config(settings)
    monkeypatch.setattr("fx.data.config.settings", lambda: settings)
    runtime = office_relay_config()
    assert runtime.unresolved_paths == ("identity_file",)
    resolved = resolve_office_relay_config(runtime, record)
    assert canonical_office_argv(command, resolved) == generated.argv()


def test_office_path_receipt_is_required_and_checked_for_unresolved_settings(monkeypatch, tmp_path):
    import yaml

    settings = yaml.safe_load(
        "bridge:\n  port: 8791\n  bind: 127.0.0.1\n"
        "shadow:\n  workers:\n    windows-office:\n"
        "      host: 100.64.1.2\n      user: office-user\n"
        "      identity_file: ${H4_FIXTURE_DIR}/identity\n"
        f"      known_hosts_file: {json.dumps(str(tmp_path / 'known_hosts'))}\n"
        "      enabled: true\n      port: 2222\n")
    monkeypatch.setattr("fx.shadow.hosts.shutil.which", lambda _name: "/usr/bin/ssh")
    monkeypatch.setenv("H4_FIXTURE_DIR", "/nonexistent/Office Keys")
    generated = office_relay_config(settings)
    record_path = tmp_path / "office-relay-paths.json"
    write_office_relay_record(record_path, generated)
    command = generated.baseline_argv()

    monkeypatch.delenv("H4_FIXTURE_DIR")
    unresolved = office_relay_config(settings)
    assert resolve_office_relay_config(unresolved, record_path).argv() == generated.argv()
    with pytest.raises(ValueError, match="沒有可信路徑紀錄"):
        resolve_office_relay_config(unresolved, tmp_path / "missing.json")

    saved = record_path.read_text(encoding="utf-8")
    record_path.write_text("not json", encoding="utf-8")
    with pytest.raises(ValueError, match="路徑紀錄"):
        resolve_office_relay_config(unresolved, record_path)
    record_path.write_text(saved, encoding="utf-8")
    tampered = json.loads(saved)
    tampered["identity_file"] = "/another/valid/identity"
    record_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="checksum"):
        resolve_office_relay_config(unresolved, record_path)
    write_office_relay_record(record_path, generated)

    different_settings = dict(settings)
    different_settings["bridge"] = {**settings["bridge"], "port": 8792}
    different = office_relay_config(different_settings)
    with pytest.raises(ValueError, match="設定不一致"):
        resolve_office_relay_config(different, record_path)

    # With all variables present, the current typed config is authoritative;
    # a stale/corrupt receipt must not prevent exact current argv validation.
    monkeypatch.setenv("H4_FIXTURE_DIR", "/different/Office Keys")
    expanded = office_relay_config(settings)
    record_path.write_text("corrupt stale receipt", encoding="utf-8")
    assert resolve_office_relay_config(expanded, record_path).argv() == expanded.argv()
    assert runner._office_command_matches(expanded.argv(), expanded.wait_host,
                                          expanded.bridge_port, expanded)
    assert not runner._office_command_matches(command, expanded.wait_host,
                                              expanded.bridge_port, expanded, record_path)
