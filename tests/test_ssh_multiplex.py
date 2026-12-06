"""Opt-in SSH connection reuse for short remote research calls."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import threading

import pytest

from fx.shadow import hosts as hosts_module
from fx.shadow.hosts import Host, load_hosts, run_multiplexed
from fx.web import optimize_remote

MUX_FLAGS = ("ControlMaster=auto", "ControlPersist=30")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A private HOME; pytest temp paths exceed the socket length guard, so lift it."""
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setattr(hosts_module, "_MUX_SOCKET_MAX_LEN", 4096)
    monkeypatch.setattr(hosts_module.shutil, "which", lambda name: None)
    return root


def _settings(**options):
    return {"shadow": {"workers": {"win": {
        "host": "worker.example", "user": "fxoffice", "port": 9090,
        "identity_file": "/keys/id", "known_hosts_file": "/keys/known",
        **options,
    }}}}


def _host(**options) -> Host:
    return load_hosts(_settings(**options))["win"]


HARDENING = [
    "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=/keys/known",
    "-o", "GlobalKnownHostsFile=none", "-o", "IdentitiesOnly=yes",
    "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no",
    "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes",
]
SSH_GOLDEN = ["ssh", "-T", "-p", "9090", *HARDENING, "-o", "RequestTTY=no",
              "-o", "ConnectTimeout=3", "-o", "ServerAliveInterval=5", "-o", "ConnectionAttempts=1",
              "-i", "/keys/id", "-o", "BatchMode=yes", "fxoffice@worker.example"]
SCP_PREFIX = ["scp", "-P", "9090", *HARDENING, "-o", "ConnectTimeout=3", "-o", "ServerAliveInterval=5",
              "-o", "ConnectionAttempts=1", "-o", "BatchMode=yes", "-i", "/keys/id"]


def _all_argv(host, mux):
    return {
        "command": host.command("hostname", mux=mux),
        "upload": host.upload_command("local.zip", "jobs/a.zip", mux=mux),
        "download": host.download_command("jobs/a.zip", "local.zip", mux=mux),
        "worker": host.worker_command(mux=mux),
    }


def test_argv_is_byte_for_byte_unchanged_when_off_or_not_requested(home):
    golden = {
        "command": [*SSH_GOLDEN, "hostname"],
        "upload": [*SCP_PREFIX, "local.zip", "fxoffice@worker.example:jobs/a.zip"],
        "download": [*SCP_PREFIX, "fxoffice@worker.example:jobs/a.zip", "local.zip"],
        "worker": [*SSH_GOLDEN, "cd /d .fx-shadow-worker && python -u -m fx.shadow.worker"],
    }
    off = _host()
    assert off.multiplex_persist_s == 0
    on = _host(multiplex_persist_s=30)
    # Default call shape (no mux argument) is what every existing caller uses.
    assert off.command("hostname") == golden["command"]
    assert off.upload_command("local.zip", "jobs/a.zip") == golden["upload"]
    assert off.download_command("jobs/a.zip", "local.zip") == golden["download"]
    assert off.worker_command() == golden["worker"]
    assert _all_argv(off, mux=True) == golden          # setting 0: request ignored
    assert _all_argv(on, mux=False) == golden          # enabled but not requested
    assert not off.multiplexing() and not (home / ".fxcm").exists()


def test_multiplexed_argv_adds_only_control_options_in_private_dir(home):
    host = _host(multiplex_persist_s=30)
    argv = _all_argv(host, mux=True)
    plain = _all_argv(host, mux=False)
    directory = home / ".fxcm"
    path = host.control_path()
    assert path.parent == directory and re.fullmatch(r"[0-9a-f]{20}", path.name)
    extra = ["-o", "ControlMaster=auto", "-o", f"ControlPath={path}", "-o", "ControlPersist=30"]
    for name, value in argv.items():
        start = value.index("ControlMaster=auto") - 1
        assert value[start:start + 6] == extra
        assert value[:start] + value[start + 6:] == plain[name], name
        for option in ("StrictHostKeyChecking=yes", "IdentitiesOnly=yes", "ForwardAgent=no",
                       "ClearAllForwardings=yes", "BatchMode=yes", "GlobalKnownHostsFile=none"):
            assert option in value
    info = directory.lstat()
    assert stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
    assert info.st_uid == os.getuid()


def test_control_socket_is_distinct_per_host_configuration(home):
    a = _host(multiplex_persist_s=30)
    b = _host(multiplex_persist_s=30, identity_file="/keys/other")
    c = _host(multiplex_persist_s=30, port=22)
    assert len({a.control_path(), b.control_path(), c.control_path()}) == 3


def test_configured_sftp_window_is_applied_to_upload_and_download_only(home):
    host = _host(multiplex_persist_s=30, scp_sftp_options=["nrequests=4", "buffer=8192"])
    for argv in (host.upload_command("local.zip", "jobs/a.zip"),
                 host.download_command("jobs/a.zip", "local.zip")):
        assert argv[1:5] == ["-X", "nrequests=4", "-X", "buffer=8192"]
    assert all("-X" not in part for part in host.command("hostname"))


def test_sftp_resume_command_keeps_host_pin_and_window(home):
    host = _host(host_key_alias="legacy-pin", multiplex_persist_s=30,
                 scp_sftp_options=["nrequests=4", "buffer=8192"])
    argv = host.sftp_resume_command(mux=True)
    assert argv[0].endswith("sftp") and argv[argv.index("-b") + 1] == "-"
    assert "HostKeyAlias=legacy-pin" in argv
    assert "ControlMaster=auto" in argv
    assert "nrequests=4" in argv and "buffer=8192" in argv
    assert "StrictHostKeyChecking=yes" in argv


@pytest.mark.parametrize("value", ["nrequests=0", "nrequests=65", "buffer=1", "buffer=999999",
                                    "ProxyCommand=bad", "nrequests=1;echo-bad"])
def test_sftp_window_rejects_unsafe_options(value):
    with pytest.raises(ValueError, match="scp_sftp_options"):
        load_hosts(_settings(scp_sftp_options=[value]))


def test_loose_socket_dir_is_tightened_and_unsafe_dir_disables_reuse(home, tmp_path):
    directory = home / ".fxcm"
    directory.mkdir(mode=0o755)
    os.chmod(directory, 0o755)
    host = _host(multiplex_persist_s=30)
    assert host.multiplexing()
    assert stat.S_IMODE(directory.lstat().st_mode) == 0o700
    directory.rmdir()
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    directory.symlink_to(target)
    assert not host.multiplexing()
    assert host.command("hostname", mux=True) == host.command("hostname")


def test_socket_path_too_long_disables_reuse(home, monkeypatch):
    monkeypatch.setattr(hosts_module, "_MUX_SOCKET_MAX_LEN", 10)
    host = _host(multiplex_persist_s=30)
    assert host.control_path() is None
    assert host.command("hostname", mux=True) == host.command("hostname")


@pytest.mark.parametrize("value", [0, 1, 30, 120])
def test_multiplex_setting_accepts_small_range(value):
    assert _host(multiplex_persist_s=value).multiplex_persist_s == value


@pytest.mark.parametrize("value", [-1, 121, 3600, True, 2.5, "30", None])
def test_multiplex_setting_rejects_invalid_values(value):
    with pytest.raises(ValueError, match="multiplex_persist_s"):
        load_hosts(_settings(multiplex_persist_s=value))


def test_repository_settings_enable_reuse_for_both_workers_with_route_specific_deadlines():
    from fx.data import config

    workers = config.settings()["shadow"]["workers"]
    assert workers["windows-office"].get("multiplex_persist_s") == 30
    assert workers["windows-mt4"].get("multiplex_persist_s") == 30
    loaded = load_hosts(config.settings())
    assert loaded["windows-mt4"].multiplex_persist_s == 30
    assert loaded["windows-mt4"].connect_timeout_s == 30
    assert loaded["windows-mt4"].probe_timeout_s == 60
    assert loaded["windows-mt4"].estimated_rtt_ms == 350
    assert loaded["windows-mt4"].market_cache_only is True
    assert loaded["windows-mt4"].scp_sftp_options == ("nrequests=4", "buffer=8192")
    assert loaded["windows-office"].scp_sftp_options == ("nrequests=4", "buffer=8192")
    assert loaded["windows-office"].research_enabled is True   # 2026-11-22 用戶同意辦公室接研究運算


def _recording_run(codes):
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        code = codes[len(calls) - 1]
        if kwargs.get("check") and code:
            raise subprocess.CalledProcessError(code, argv)
        return subprocess.CompletedProcess(argv, code, "", "")
    return calls, run


def test_short_control_call_retries_once_without_reuse_on_ssh_255(home, monkeypatch):
    host = _host(multiplex_persist_s=30)
    stale = host.control_path()
    stale.write_text("")                                   # stand-in for a broken socket
    calls, run = _recording_run([255, 0])
    monkeypatch.setattr(optimize_remote.subprocess, "run", run)
    result = optimize_remote._ps(host, "Write-Output ok", timeout=5, mux=True)
    assert result.returncode == 0 and len(calls) == 2
    assert "ControlMaster=auto" in calls[0] and "ControlMaster=auto" not in calls[1]
    assert calls[1][:-1] == host.command("hostname")[:-1]  # plain retry is the classic argv
    assert not stale.exists()


def test_reuse_failure_other_than_transport_is_not_retried(home, monkeypatch):
    host = _host(multiplex_persist_s=30)
    calls, run = _recording_run([4])
    monkeypatch.setattr(optimize_remote.subprocess, "run", run)
    assert optimize_remote._ps(host, "exit 4", timeout=5, check=False, mux=True).returncode == 4
    assert len(calls) == 1


def test_unmultiplexed_255_is_not_retried(home, monkeypatch):
    host = _host(multiplex_persist_s=30)
    calls, run = _recording_run([255])
    monkeypatch.setattr(optimize_remote.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="255"):
        optimize_remote._ps(host, "Write-Output ok", timeout=5)
    assert len(calls) == 1 and "ControlMaster=auto" not in calls[0]


def test_cancelable_reuse_retry_and_scp_retry_on_any_failure(home, monkeypatch):
    host = _host(multiplex_persist_s=30)
    seen = []
    codes = iter([255, 0, 1, 0])

    def communicate(argv, **kwargs):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, next(codes), "", "")

    monkeypatch.setattr(optimize_remote, "_communicate_cancelable", communicate)
    optimize_remote._ps(host, "Write-Output ok", timeout=5, cancel_event=threading.Event(), mux=True)
    # scp reports a lost connection as exit 1; uploads are idempotent.
    optimize_remote._upload(host, Path("local.zip"), "jobs/a.zip", 5, cancel_event=threading.Event(), mux=True)
    assert ["ControlMaster=auto" in argv for argv in seen] == [True, False, True, False]
    assert seen[2][0].endswith("scp") and seen[3][0].endswith("scp")


def test_upload_failure_keeps_only_sanitized_scp_category_and_code(home, monkeypatch):
    host = _host(multiplex_persist_s=30)
    monkeypatch.setattr(optimize_remote, "run_multiplexed",
                        lambda _host, build, run, **_kw: run(build(False)))
    monkeypatch.setattr(optimize_remote, "_communicate_cancelable",
        lambda argv, **_kw: subprocess.CompletedProcess(
            argv, 1, "", "scp: user private/path: No space left on device"))
    with pytest.raises(optimize_remote.RemoteUploadError) as raised:
        optimize_remote._upload(host, Path("local-secret.zip"), "jobs/private.zip", 5,
                                cancel_event=threading.Event(), mux=True)
    assert raised.value.returncode == 1
    assert raised.value.failure_kind == "remote_disk_full"
    assert "local-secret" not in str(raised.value)
    assert "private/path" not in str(raised.value)


def test_resumable_upload_recovers_partial_file_and_verifies_sha(home, tmp_path, monkeypatch):
    import hashlib

    from dataclasses import replace
    host = replace(_host(multiplex_persist_s=30,
                         scp_sftp_options=["nrequests=4", "buffer=8192"]), id="windows-mt4")
    source = tmp_path / "bundle with spaces.zip"
    content = b"artifact-data-" * 4096
    source.write_bytes(content)
    remote_file = tmp_path / "remote.part"
    calls = []

    def communicate(argv, *, input_data, **_kwargs):
        calls.append((list(argv), input_data))
        # Emulate SFTP reput after a data-phase disconnect: first attempt leaves
        # a prefix, second appends only the remaining bytes.
        if len(calls) == 1:
            remote_file.write_bytes(content[:10000])
            return subprocess.CompletedProcess(argv, 255, "", "connection closed")
        with remote_file.open("ab") as out:
            out.write(content[remote_file.stat().st_size:])
        return subprocess.CompletedProcess(argv, 0, "", "")

    exists_states = iter([False, True])
    def verify(_host, script, **_kwargs):
        if "Test-Path" in script:
            return subprocess.CompletedProcess([], 0, json.dumps({"exists": next(exists_states)}), "")
        assert "Get-FileHash" in script
        return subprocess.CompletedProcess([], 0, json.dumps({
            "length": remote_file.stat().st_size,
            "sha256": hashlib.sha256(remote_file.read_bytes()).hexdigest()}), "")

    monkeypatch.setattr(optimize_remote, "_communicate_cancelable", communicate)
    monkeypatch.setattr(optimize_remote, "_ps", verify)
    size = optimize_remote._upload_resumable(host, source, ".fx-shadow-worker/jobs/attempt/input.zip", 10,
                                             cancel_event=threading.Event(), mux=True,
                                             retry_delay_s=0)
    assert size == len(content)
    assert remote_file.read_bytes() == content
    assert len(calls) == 2
    assert "put" in calls[0][1] and "reput" in calls[1][1]
    assert all("input.zip" in batch for _, batch in calls)
    assert all(argv[0].endswith("sftp") for argv, _ in calls)


def test_resumable_upload_stops_retrying_on_cancel(home, tmp_path, monkeypatch):
    from dataclasses import replace
    host = replace(_host(multiplex_persist_s=30), id="windows-mt4")
    source = tmp_path / "bundle.zip"
    source.write_bytes(b"bundle")
    event = threading.Event()
    calls = []

    def run(_host, build, operation, **_kwargs):
        return operation(build(False))

    def communicate(argv, **kwargs):
        calls.append(argv)
        event.set()
        return subprocess.CompletedProcess(argv, 255, "", "connection closed")

    monkeypatch.setattr(optimize_remote, "_ps", lambda *_a, **_k:
                        subprocess.CompletedProcess([], 0, json.dumps({"exists": False}), ""))

    monkeypatch.setattr(optimize_remote, "run_multiplexed", run)
    monkeypatch.setattr(optimize_remote, "_communicate_cancelable", communicate)
    with pytest.raises(RuntimeError, match="停止"):
        optimize_remote._upload_resumable(host, source, ".fx-shadow-worker/jobs/attempt/input.zip", 10,
                                          cancel_event=event, mux=True, retry_delay_s=0)
    assert len(calls) == 1


@pytest.mark.parametrize("remote", ["jobs/run/result.json", "jobs/run/result.zip"])
def test_result_download_retries_only_transient_disconnect(home, tmp_path, monkeypatch, remote):
    host = _host(multiplex_persist_s=30)
    output = tmp_path / Path(remote).name
    calls = []

    def run(argv, **kwargs):
        calls.append((list(argv), kwargs["timeout"]))
        if len(calls) == 1:
            output.write_bytes(b"partial")
            return subprocess.CompletedProcess(argv, 1, "", "Connection closed by worker")
        output.write_bytes(b"verified artifact")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(optimize_remote.subprocess, "run", run)
    monkeypatch.setattr(optimize_remote.time, "sleep", lambda _seconds: None)
    attempts = []
    result = optimize_remote.download_result_with_retry(
        host, remote, output, timeout=20, retry_delay_s=0, attempts_out=attempts)
    assert result.returncode == 0 and output.read_bytes() == b"verified artifact"
    assert len(calls) == 2 and attempts == [1, 2]
    assert "ControlMaster=auto" in calls[0][0] and "ControlMaster=auto" not in calls[1][0]


@pytest.mark.parametrize("stderr", [
    "Permission denied (publickey). Connection closed",
    "No such file or directory; connection closed",
    "scp: remote write failed: No space left on device; connection closed",
])
def test_result_download_does_not_retry_permanent_failure(home, tmp_path, monkeypatch, stderr):
    host = _host(multiplex_persist_s=30)
    output = tmp_path / "result.json"
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        output.write_bytes(b"partial")
        return subprocess.CompletedProcess(argv, 1, "", stderr)

    monkeypatch.setattr(optimize_remote.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        optimize_remote.download_result_with_retry(host, "jobs/run/result.json", output,
                                                   timeout=20, retry_delay_s=0)
    assert len(calls) == 1 and not output.exists()


def test_result_download_cancellation_stops_before_retry(home, tmp_path, monkeypatch):
    host = _host(multiplex_persist_s=30)
    output = tmp_path / "result.zip"
    cancelled = threading.Event()
    calls = []

    def communicate(argv, **_kwargs):
        calls.append(argv)
        output.write_bytes(b"partial")
        cancelled.set()
        raise RuntimeError("平台已停止；本地傳輸已停止")

    monkeypatch.setattr(optimize_remote, "_communicate_cancelable", communicate)
    with pytest.raises(RuntimeError, match="已停止"):
        optimize_remote.download_result_with_retry(host, "jobs/run/result.zip", output,
                                                   timeout=20, cancel_event=cancelled,
                                                   retry_delay_s=0)
    assert len(calls) == 1 and not output.exists()


@pytest.mark.parametrize(("initial_state", "expected_retry"), [
    ("missing", "put"), ("empty", "reput"),
])
def test_resumable_upload_handles_missing_or_zero_length_partial(home, tmp_path, monkeypatch,
                                                                 initial_state, expected_retry):
    import hashlib
    from dataclasses import replace
    host = replace(_host(multiplex_persist_s=30), id="windows-mt4")
    source = tmp_path / "input.zip"
    content = b"missing-or-zero-recovery" * 300
    source.write_bytes(content)
    remote_file = tmp_path / "remote.part"
    calls = []
    exist_calls = iter([False, initial_state == "empty"])

    def communicate(argv, *, input_data, **_kwargs):
        calls.append(input_data)
        if len(calls) == 1:
            if initial_state == "empty":
                remote_file.write_bytes(b"")
            return subprocess.CompletedProcess(argv, 255, "", "connection closed")
        remote_file.write_bytes(content)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def remote_call(_host, script, **_kwargs):
        if "Test-Path" in script:
            return subprocess.CompletedProcess([], 0,
                json.dumps({"exists": next(exist_calls)}), "")
        return subprocess.CompletedProcess([], 0, json.dumps({
            "length": remote_file.stat().st_size,
            "sha256": hashlib.sha256(remote_file.read_bytes()).hexdigest()}), "")

    monkeypatch.setattr(optimize_remote, "_communicate_cancelable", communicate)
    monkeypatch.setattr(optimize_remote, "_ps", remote_call)
    assert optimize_remote._upload_resumable(host, source,
        ".fx-shadow-worker/jobs/probe/input.zip", 10,
        cancel_event=threading.Event(), retry_delay_s=0) == len(content)
    assert calls[0].startswith("put ") and calls[1].startswith(expected_retry + " ")


def test_remove_workspace_has_bounded_reliable_cleanup_check(home, monkeypatch):
    host = _host(multiplex_persist_s=30)
    calls = []
    monkeypatch.setattr(optimize_remote, "_ps", lambda _host, script, **kwargs:
                        calls.append((script, kwargs)) or subprocess.CompletedProcess([], 0, "", ""))
    optimize_remote._remove_workspace(host, "jobs/probe-job")
    script, options = calls[0]
    assert options["timeout"] == 60 and options["mux"] is True
    assert "Remove-Item -LiteralPath $p -Recurse -Force -ErrorAction Stop" in script
    assert "workspace cleanup incomplete" in script


def test_timeouts_and_cancellation_are_not_retried(home):
    host = _host(multiplex_persist_s=30)
    calls = []

    def run(argv):
        calls.append(argv)
        raise RuntimeError("平台已停止；本地傳輸已停止")

    with pytest.raises(RuntimeError, match="平台已停止"):
        run_multiplexed(host, lambda m: host.command("hostname", mux=m), run)
    assert len(calls) == 1


def test_dispatch_probe_reuses_and_falls_back(home, monkeypatch):
    host = _host(multiplex_persist_s=30)
    reply = json.dumps({"ok": True, "protocol": 1, "platform": "Windows", "host": "office"})
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        code = 255 if len(calls) == 1 else 0
        return subprocess.CompletedProcess(argv, code, reply + "\n" if code == 0 else "", "")

    monkeypatch.setattr(hosts_module.subprocess, "run", run)
    assert hosts_module.probe(host, mux=True)["status"] == "worker_ready"
    assert ["ControlMaster=auto" in argv for argv in calls] == [True, False]
    calls.clear()
    hosts_module.probe(host)                               # status-page probe: unchanged
    assert len(calls) == 1 and "ControlMaster=auto" not in calls[0]


def test_probe_uses_host_specific_deadline_for_slow_vpn_path(monkeypatch):
    host = _host(connect_timeout_s=10, probe_timeout_s=15)
    reply = json.dumps({"ok": True, "protocol": 1, "platform": "Windows", "host": "home"})
    timeouts = []

    def run(argv, **kwargs):
        timeouts.append(kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, reply + "\n", "")

    monkeypatch.setattr(hosts_module.subprocess, "run", run)
    assert hosts_module.probe(host)["status"] == "worker_ready"
    assert timeouts == [15]


def test_close_masters_only_talks_to_existing_sockets(home, monkeypatch):
    on = _host(multiplex_persist_s=30)
    off = load_hosts(_settings())["win"]
    calls, run = _recording_run([0])
    monkeypatch.setattr(hosts_module.subprocess, "run", run)
    assert hosts_module.close_masters({"a": on, "b": off}) == 0 and calls == []
    on.control_path().write_text("")
    assert hosts_module.close_masters([on, off]) == 1
    assert calls == [["ssh", "-o", f"ControlPath={on.control_path()}", "-p", "9090",
                      "-O", "exit", "fxoffice@worker.example"]]


def test_shadow_worker_session_is_never_multiplexed(home, monkeypatch):
    from fx.shadow import remote as shadow_remote

    host = _host(multiplex_persist_s=30)
    started = []

    def popen(argv, **kwargs):
        started.append(list(argv))
        raise OSError("stop here")

    monkeypatch.setattr(shadow_remote.subprocess, "Popen", popen)
    with pytest.raises(shadow_remote.RemoteError):
        shadow_remote.RemoteWorker(host)._request({"op": "ping"})
    assert started == [host.worker_command()]
    assert not any("Control" in part for part in started[0])


def _decoded(argv):
    match = re.search(r"-EncodedCommand (\S+)", argv[-1])
    return base64.b64decode(match.group(1)).decode("utf-16-le") if match else ""


def test_screen_compute_launch_is_not_multiplexed_but_transfers_are(home, tmp_path, monkeypatch):
    from fx.screen import remote
    from fx.web import market_cache
    from test_screen_remote import synthetic_spec

    spec = synthetic_spec(tmp_path)
    host = Host("test-worker", "windows.example", "worker", tmp_path / "identity", tmp_path / "known-hosts",
                multiplex_persist_s=30)
    monkeypatch.setattr(remote, "load_hosts", lambda _: {host.id: host})
    monkeypatch.setattr(market_cache, "begin_use", lambda *a, **k: True)
    monkeypatch.setattr(market_cache, "prepare_workspace", lambda *a, **k: None)
    monkeypatch.setattr(market_cache, "stage_objects", lambda *a, **k: None)
    monkeypatch.setattr(market_cache, "end_use", lambda *a, **k: None)
    monkeypatch.setattr(optimize_remote, "_remove_workspace", lambda *a, **k: None)
    canned = {"trades": [], "seconds": 0.5, "n_rejects": 0, "n_decisions": 3}
    monkeypatch.setattr(remote, "_read_result", lambda *a: dict(canned))
    seen = []
    result_downloads = 0

    def communicate(argv, **kwargs):
        nonlocal result_downloads
        seen.append(list(argv))
        if argv[0].endswith("scp") and str(argv[-1]).endswith("result.json"):
            result_downloads += 1
            if result_downloads == 1:
                Path(argv[-1]).write_bytes(b"partial")
                return subprocess.CompletedProcess(argv, 255, "", "Connection closed by worker")
            Path(argv[-1]).write_bytes(b"{}\n")
        script = _decoded(argv)
        if "--screen-manifest-sha256" in script:
            sha = re.search(r"--screen-manifest-sha256 '([0-9a-f]{64})'", script).group(1)
            body = {"ok": True, "manifest_sha256": sha, "result_sha256": "a" * 64}
            return subprocess.CompletedProcess(argv, 0, json.dumps(body) + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(optimize_remote, "_communicate_cancelable", communicate)
    assert remote.run_remote(host, spec, cancel_event=threading.Event()) == canned
    launches = [argv for argv in seen if "--screen-manifest-sha256" in _decoded(argv)]
    transfers = [argv for argv in seen if argv[0].endswith("scp")]
    assert len(launches) == 1
    assert not any("Control" in part for part in launches[0])
    assert launches[0][:-1] == host.command("hostname")[:-1]
    assert len(transfers) == 5                             # three uploads and two result attempts
    assert all("ControlMaster=auto" in argv for argv in transfers[:4])
    assert "ControlMaster=auto" not in transfers[4]
