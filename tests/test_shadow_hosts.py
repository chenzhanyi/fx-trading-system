import pytest
from pathlib import Path
from fx.shadow.hosts import load_hosts


def settings(**worker_options):
    return {"shadow": {"workers": {"win": {
        "host": "worker.example", "user": "fxoffice",
        "identity_file": "~/.ssh/id_ed25519", "known_hosts_file": "~/.ssh/known_hosts",
        **worker_options,
    }}}}


def test_explicit_remote_home_is_used_for_ssh_scp_and_powershell():
    host = load_hosts(settings(remote_root=".fx-shadow-worker",
                               remote_home=r"C:\Users\fxoffice"))["win"]

    assert host.worker_command()[-1].startswith(
        "cd /d C:\\Users\\fxoffice\\.fx-shadow-worker &&")
    assert host.upload_command("local.zip", ".fx-shadow-worker/jobs/a/input.zip")[-1] == (
        "fxoffice@worker.example:C:/Users/fxoffice/.fx-shadow-worker/jobs/a/input.zip")
    assert host.download_command(".fx-shadow-worker/jobs/a/result.zip", "result.zip")[-2] == (
        "fxoffice@worker.example:C:/Users/fxoffice/.fx-shadow-worker/jobs/a/result.zip")
    assert host.powershell_home == "'C:\\Users\\fxoffice'"
    assert host.powershell_worker_root == "(Join-Path 'C:\\Users\\fxoffice' '.fx-shadow-worker')"
    assert host.worker_path("cache/data.parquet") == (
        "C:/Users/fxoffice/.fx-shadow-worker/cache/data.parquet")


def test_legacy_relative_worker_paths_remain_relative_to_ssh_home():
    host = load_hosts(settings())["win"]
    assert host.worker_command()[-1].startswith("cd /d .fx-shadow-worker &&")
    assert host.upload_command("local.zip", "jobs/a.zip")[-1].endswith(":jobs/a.zip")
    assert host.powershell_home == "$env:USERPROFILE"
    assert host.powershell_worker_root == "(Join-Path $env:USERPROFILE '.fx-shadow-worker')"
    assert host.worker_path("cache/a.parquet") == ".fx-shadow-worker/cache/a.parquet"
    assert "ConnectTimeout=3" in host.command("hostname")
    assert "ConnectTimeout=3" in host.upload_command("local.zip", "jobs/a.zip")


def test_a_screen_requires_the_configured_worker_to_opt_in():
    from fx.shadow.hosts import a_screen_market_cache

    with a_screen_market_cache("win"):
        assert not load_hosts(settings())["win"].market_cache_only
        assert load_hosts(settings(screen_a_cache_only=True))["win"].market_cache_only
    with a_screen_market_cache("other"):
        assert not load_hosts(settings(screen_a_cache_only=True))["win"].market_cache_only
        assert load_hosts(settings(market_cache_only=True))["win"].market_cache_only
    with pytest.raises(ValueError, match="screen_a_cache_only"):
        load_hosts(settings(screen_a_cache_only="true"))


def test_connect_timeout_is_configurable_for_ssh_and_scp():
    host = load_hosts(settings(connect_timeout_s=10))["win"]
    assert "ConnectTimeout=10" in host.command("hostname")
    assert "ConnectTimeout=10" in host.upload_command("local.zip", "jobs/a.zip")
    assert "ConnectTimeout=10" in host.download_command("jobs/a.zip", "local.zip")


def test_research_role_is_separate_from_worker_availability_and_probe_deadline():
    shadow_only = load_hosts(settings(research_enabled=False, probe_timeout_s=15))["win"]
    normal = load_hosts(settings())["win"]
    assert shadow_only.enabled and not shadow_only.research_enabled
    assert shadow_only.probe_timeout_s == 15
    assert normal.research_enabled and normal.probe_timeout_s == 5


def test_host_key_alias_is_used_by_every_ssh_and_scp_entrypoint():
    host = load_hosts(settings(host="100.83.90.53", host_key_alias="192.168.1.75"))["win"]
    expected = "HostKeyAlias=192.168.1.75"
    assert expected in host.command("hostname")
    assert expected in host.worker_command()
    assert expected in host.upload_command("local.zip", "jobs/a.zip")
    assert expected in host.download_command("jobs/a.zip", "local.zip")
    assert host.destination == "fxoffice@100.83.90.53"


def test_bracketed_known_hosts_port_alias_is_preserved_for_office_tailscale():
    host = load_hosts(settings(host="100.86.44.110", port=22,
                              host_key_alias="[127.0.0.1]:9090"))["win"]
    expected = "HostKeyAlias=[127.0.0.1]:9090"
    assert host.destination == "fxoffice@100.86.44.110"
    assert host.port == 22
    assert expected in host.command("hostname")
    assert expected in host.upload_command("local.zip", "jobs/a.zip")
    assert expected in host.download_command("jobs/a.zip", "local.zip")


def test_host_key_alias_rejects_shell_tokens():
    with pytest.raises(ValueError, match="host"):
        load_hosts(settings(host_key_alias="192.168.1.75;echo-bad"))


@pytest.mark.parametrize("alias", ["[999.0.0.1]:9090", "[127.0.0.1]:65536", "[::1]:9090", "[127.0.0.1]:bad"])
def test_host_key_alias_rejects_invalid_bracketed_port(alias):
    with pytest.raises(ValueError, match="host_key_alias"):
        load_hosts(settings(host_key_alias=alias))


@pytest.mark.parametrize("timeout", [0, 61, True, 3.5, "10"])
def test_connect_timeout_rejects_invalid_values(timeout):
    with pytest.raises(ValueError, match="connect_timeout_s"):
        load_hosts(settings(connect_timeout_s=timeout))


@pytest.mark.parametrize("remote_home", [None, r"C:\Users\fxoffice"])
def test_scp_rejects_colon_in_relative_transfer_path(remote_home):
    host = load_hosts(settings(remote_home=remote_home))["win"]
    with pytest.raises(ValueError, match="冒號"):
        host.upload_command("local.zip", "folder/foo:bar.zip")


@pytest.mark.parametrize("remote_home", [None, r"C:\Users\fxoffice"])
def test_deploy_places_archive_in_home_and_moves_only_worker_root(tmp_path, monkeypatch, remote_home):
    import base64
    import zipfile
    from fx.shadow import deploy as deploy_module

    host = load_hosts(settings(python=r"runtime\python.exe", remote_home=remote_home))["win"]
    runtime = tmp_path / "python.zip"
    with zipfile.ZipFile(runtime, "w") as archive:
        archive.writestr("python.exe", b"fake executable")
        archive.writestr("python314._pth", "python314.zip\n.")
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    with zipfile.ZipFile(wheels / "sample.whl", "w") as wheel:
        wheel.writestr("sample.py", "value = 1\n")
    root = tmp_path / "repo"
    (root / "src/fx/shadow").mkdir(parents=True)
    (root / "src/fx/shadow/worker.py").write_text("# worker\n")
    monkeypatch.setattr(deploy_module, "ROOT", root)
    monkeypatch.setattr(deploy_module, "probe", lambda *args, **kwargs: {
        "status": "worker_ready", "platform": "Windows", "deps_sha256": "a" * 64})
    class Freeze:
        @staticmethod
        def deps_sha256():
            return {"combined": "a" * 64}
    monkeypatch.setitem(__import__("sys").modules, "fx.stratgen.freeze", Freeze)
    calls = []
    remote_files = {}
    class Proc:
        stdout = "[]"
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[0].endswith("scp"):
            remote_files[argv[-1]] = Path(argv[-2]).read_bytes()
        return Proc()
    monkeypatch.setattr(deploy_module.subprocess, "run", run)

    deploy_module.deploy(host, runtime, wheels)
    deploy_module.deploy(host, runtime, wheels)

    uploads = [argv for argv, _ in calls if argv[0].endswith("scp")]
    scripts = [base64.b64decode(argv[-1].split()[-1]).decode("utf-16-le")
               for argv, _ in calls if "powershell" in argv[-1] and "EncodedCommand" in argv[-1]
               and "$stage =" in base64.b64decode(argv[-1].split()[-1]).decode("utf-16-le")]
    script = scripts[0]
    import re
    digests = [re.search(r"-ne '([0-9a-f]{64})'", value).group(1) for value in scripts]
    assert digests[0] == digests[1]
    upload = uploads[-1][-1]
    import io
    package = b"".join(data for path, data in sorted(remote_files.items()) if path.endswith(".part"))
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        assert archive.read("runtime/python.exe") == b"fake executable"
    if remote_home:
        assert "$root = (Join-Path 'C:\\Users\\fxoffice' '.fx-shadow-worker')" in script
        assert "$zip = Join-Path 'C:\\Users\\fxoffice' 'fx-shadow-" in script
        assert upload.startswith("fxoffice@worker.example:C:/Users/fxoffice/.fx-shadow-transfer-")
    else:
        assert "$root = (Join-Path $env:USERPROFILE '.fx-shadow-worker')" in script
        assert "$zip = Join-Path $env:USERPROFILE 'fx-shadow-" in script
        assert upload.startswith("fxoffice@worker.example:.fx-shadow-transfer-")
    assert "$stage = $root + '-'" in script
    assert "Move-Item -LiteralPath $root -Destination $previous" in script
    assert "Move-Item -LiteralPath $env:USERPROFILE" not in script
    assert "$partStream" in script and "$input=" not in script
    assert script.index("Worker package checksum mismatch") < script.index("Expand-Archive")


def test_deploy_keeps_dedicated_worker_root_guard_with_explicit_home(tmp_path):
    from fx.shadow.deploy import deploy

    host = load_hosts(settings(remote_home=r"C:\Users\fxoffice", remote_root="workers",
                               python=r"runtime\python.exe"))["win"]
    with pytest.raises(ValueError, match="部署目錄"):
        deploy(host, tmp_path / "missing.zip", tmp_path / "missing-wheels")


def test_deploy_skips_remote_chunk_with_matching_hash(tmp_path, monkeypatch):
    import base64
    import zipfile
    from fx.shadow import deploy as deploy_module

    host = load_hosts(settings(python=r"runtime\python.exe"))["win"]
    runtime = tmp_path / "python.zip"
    with zipfile.ZipFile(runtime, "w") as archive:
        archive.writestr("python.exe", b"exe")
        archive.writestr("python314._pth", ".")
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    with zipfile.ZipFile(wheels / "sample.whl", "w") as wheel:
        wheel.writestr("sample.py", "x=1")
    root = tmp_path / "repo"
    (root / "src/fx").mkdir(parents=True)
    monkeypatch.setattr(deploy_module, "ROOT", root)
    monkeypatch.setattr(deploy_module, "probe", lambda *a, **k: {
        "status": "worker_ready", "platform": "Windows", "deps_sha256": "a" * 64})
    class Freeze:
        @staticmethod
        def deps_sha256(): return {"combined": "a" * 64}
    monkeypatch.setitem(__import__("sys").modules, "fx.stratgen.freeze", Freeze)
    calls = []
    class Proc:
        stdout = "0"  # PowerShell 5 emits a scalar for a one-element JSON array.
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return Proc()
    monkeypatch.setattr(deploy_module.subprocess, "run", run)

    deploy_module.deploy(host, runtime, wheels)

    scp_calls = [argv for argv, _ in calls if argv[0].endswith("scp")]
    assert len(scp_calls) == 1
    assert scp_calls[0][-1].endswith("manifest.json")
    check_timeout = next(kwargs["timeout"] for argv, kwargs in calls
                         if "EncodedCommand" in argv[-1] and "ConvertTo-Json" in
                         base64.b64decode(argv[-1].split()[-1]).decode("utf-16-le"))
    assert check_timeout == 30


def _deploy_fixture(tmp_path, monkeypatch, *, source_size=0):
    import zipfile
    from fx.shadow import deploy as module

    host = load_hosts(settings(python=r"runtime\python.exe"))["win"]
    runtime = tmp_path / "runtime.zip"
    with zipfile.ZipFile(runtime, "w") as archive:
        archive.writestr("python.exe", b"exe")
        archive.writestr("python314._pth", ".")
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    with zipfile.ZipFile(wheels / "pkg.whl", "w") as archive:
        archive.writestr("pkg.py", "x=1")
    root = tmp_path / "repo"
    (root / "src/fx").mkdir(parents=True)
    if source_size:
        import random
        (root / "src/fx/large.py").write_bytes(random.Random(42).randbytes(source_size))
    monkeypatch.setattr(module, "ROOT", root)
    monkeypatch.setattr(module, "probe", lambda *a, **k: {
        "status": "worker_ready", "platform": "Windows", "deps_sha256": "a" * 64})
    class Freeze:
        @staticmethod
        def deps_sha256(): return {"combined": "a" * 64}
    monkeypatch.setitem(__import__("sys").modules, "fx.stratgen.freeze", Freeze)
    return module, host, runtime, wheels


def test_deploy_retries_chunk_upload_twice_then_succeeds(tmp_path, monkeypatch):
    import subprocess
    module, host, runtime, wheels = _deploy_fixture(tmp_path, monkeypatch)
    attempts = []
    commands = []
    def run(argv, **kwargs):
        commands.append(argv)
        if argv[0].endswith("scp") and argv[-1].endswith(".part"):
            attempts.append(argv)
            if len(attempts) < 3:
                raise subprocess.CalledProcessError(1, argv)
        class Proc:
            stdout = "[]"
        return Proc()
    monkeypatch.setattr(module.subprocess, "run", run)

    module.deploy(host, runtime, wheels)

    assert len(attempts) == 3


def test_deploy_stops_after_bounded_chunk_retries_without_assembly(tmp_path, monkeypatch):
    import subprocess
    module, host, runtime, wheels = _deploy_fixture(tmp_path, monkeypatch)
    attempts = []
    commands = []
    def run(argv, **kwargs):
        commands.append(argv)
        if argv[0].endswith("scp") and argv[-1].endswith(".part"):
            attempts.append(argv)
            raise subprocess.CalledProcessError(1, argv)
        class Proc:
            stdout = "[]"
        return Proc()
    monkeypatch.setattr(module.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError):
        module.deploy(host, runtime, wheels)

    assert len(attempts) == 3
    assert not any("$stage =" in argv[-1] for argv in commands)


def test_deploy_resumes_valid_second_chunk_and_reuploads_corrupt_first(tmp_path, monkeypatch):
    import base64
    module, host, runtime, wheels = _deploy_fixture(tmp_path, monkeypatch, source_size=1_300_000)
    calls = []
    class Proc:
        stdout = "1"  # chunk 1 is valid remotely; chunk 0 is absent or corrupt
    def run(argv, **kwargs):
        calls.append(argv)
        return Proc()
    monkeypatch.setattr(module.subprocess, "run", run)

    module.deploy(host, runtime, wheels)

    chunk_uploads = [argv for argv in calls if argv[0].endswith("scp") and argv[-1].endswith(".part")]
    assert len(chunk_uploads) == 1
    assert chunk_uploads[0][-1].endswith("000000.part")
    encoded_commands = [argv[-1].split()[-1] for argv in calls
                        if "EncodedCommand" in argv[-1]]
    assert max(map(len, encoded_commands)) < 8191
    import re
    assert all(not re.search(r"\|[0-9a-f]{64}", base64.b64decode(command).decode("utf-16-le"))
               for command in encoded_commands)


def test_deploy_hash_failure_does_not_probe_or_install(tmp_path, monkeypatch):
    import base64
    import subprocess
    module, host, runtime, wheels = _deploy_fixture(tmp_path, monkeypatch)
    final_calls = []
    def run(argv, **kwargs):
        command = argv[-1]
        script = base64.b64decode(command.split()[-1]).decode("utf-16-le") if "EncodedCommand" in command else ""
        if "$stage =" in script:
            final_calls.append(script)
            raise subprocess.CalledProcessError(1, argv, stderr="Worker package checksum mismatch")
        class Proc:
            stdout = "[]"
        return Proc()
    monkeypatch.setattr(module.subprocess, "run", run)
    probed = []
    monkeypatch.setattr(module, "probe", lambda *a, **k: probed.append(True))

    with pytest.raises(subprocess.CalledProcessError):
        module.deploy(host, runtime, wheels)

    assert len(final_calls) == 1
    assert final_calls[0].index("Worker package checksum mismatch") < final_calls[0].index("Expand-Archive")
    assert "Move-Item -LiteralPath $root" in final_calls[0]
    assert not probed


def test_full_deploy_preserves_installed_client(tmp_path, monkeypatch):
    import base64
    import subprocess

    module, host, runtime, wheels = _deploy_fixture(tmp_path, monkeypatch)

    def run(argv, **kwargs):
        command = argv[-1]
        if "EncodedCommand" in command:
            script = base64.b64decode(command.split()[-1]).decode("utf-16-le")
            if "$stage =" in script:
                assert script.index("'FxWorker.exe'") < script.index("Move-Item -LiteralPath $root")
                assert "exit 69" in script
                raise subprocess.CalledProcessError(69, argv)
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(module.subprocess, "run", run)
    with pytest.raises(ValueError, match="原地更新"):
        module.deploy(host, runtime, wheels)


@pytest.mark.parametrize("remote_home", [
    r"C:\Users\fxoffice\..\other", r"C:\Users\fx office", r"C:\Users\fxoffice;whoami",
    "\\server\\share\\worker", "C:relative", "C:\\Users\\fxoffice\\$env:USERPROFILE",
    "C:\\", "C:\\Users\\.\\fxoffice",
])
def test_remote_home_rejects_unsafe_or_non_absolute_values(remote_home):
    with pytest.raises(ValueError, match="remote_home"):
        load_hosts(settings(remote_home=remote_home))


_GIB = 1024**3


def _admission(ok=True, reason=None, physical=9 * _GIB, commit=5 * _GIB):
    return {"ok": ok, "reason": reason, "physical_available_bytes": physical,
            "commit_available_bytes": commit, "required_physical_bytes": 8 * _GIB,
            "required_commit_bytes": 4 * _GIB}


def _probe_with_reply(monkeypatch, reply):
    import json
    import subprocess
    from fx.shadow import hosts as hosts_module, workstations as ws_module

    monkeypatch.setattr(hosts_module.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, stdout=json.dumps(reply) + "\n", stderr=""))
    monkeypatch.setattr(ws_module, "deps_sha256", lambda: {"combined": "a" * 64})
    return ws_module.Workstations._probe(load_hosts(settings())["win"])


def _ready(**extra):
    return {"ok": True, "protocol": 1, "host": "WIN-1", "platform": "Windows", "deps_sha256": "a" * 64, **extra}


@pytest.mark.parametrize("admission", [
    _admission(),
    _admission(False, "commit_low", commit=3 * _GIB),
    _admission(False, "physical_low", physical=2 * _GIB),
    _admission(False, "memory_api_failed", physical=None, commit=None),
])
def test_probe_copies_admission_without_changing_ready(monkeypatch, admission):
    row = _probe_with_reply(monkeypatch, _ready(admission=admission))
    assert row["state"] == "ready"
    assert row["admission"] == admission


def test_old_worker_without_admission_still_ready(monkeypatch):
    row = _probe_with_reply(monkeypatch, _ready())
    assert row["state"] == "ready" and "admission" not in row


def test_failed_ping_keeps_state_and_reports_admission(monkeypatch):
    admission = _admission(False, "physical_low", physical=2 * _GIB)
    row = _probe_with_reply(monkeypatch, {"ok": False, "error": "MemoryError: reserve", "admission": admission})
    assert row["state"] == "ssh_online" and row["error"] == "worker_not_ready"
    assert row["admission"] == admission


@pytest.mark.parametrize("broken", [
    {**_admission(), "ok": "yes"},
    {**_admission(), "reason": "commit_low"},
    _admission(False, None),
    {**_admission(), "commit_available_bytes": -1},
    {**_admission(), "required_commit_bytes": True},
    {**_admission(False, "<b>x</b>")},
])
def test_malformed_admission_is_dropped(monkeypatch, broken):
    row = _probe_with_reply(monkeypatch, _ready(admission=broken))
    assert row["state"] == "ready" and "admission" not in row


def test_probe_passes_total_physical_and_process_limit_through(monkeypatch):
    row = _probe_with_reply(monkeypatch, _ready(total_physical_bytes=16 * _GIB,
                                                process_memory_limit_bytes=2048 * 1024**2))
    assert row["state"] == "ready"
    assert row["total_physical_bytes"] == 16 * _GIB
    assert row["process_memory_limit_bytes"] == 2048 * 1024**2


@pytest.mark.parametrize("bad", [None, -1, True, "16", 1.5])
def test_probe_drops_missing_or_malformed_total_physical(monkeypatch, bad):
    row = _probe_with_reply(monkeypatch, _ready(total_physical_bytes=bad))
    assert row["state"] == "ready" and "total_physical_bytes" not in row


def test_old_worker_without_total_physical_has_no_key(monkeypatch):
    row = _probe_with_reply(monkeypatch, _ready())
    assert "total_physical_bytes" not in row and "process_memory_limit_bytes" not in row


@pytest.mark.parametrize("exclusive, profile", [(None, "light"), (True, "light"), (False, "limited")])
def test_probe_maps_exclusive_to_resource_profile(monkeypatch, exclusive, profile):
    """2026-11-22：工作站 exclusive=false ⟹ 有上限但影子與研究可並行（limited）；舊版無此欄位仍視為 light。"""
    extra = {"resource_policy": "enabled", "resource_limits_applied": True,
             "resource_limits": {"cpu_rate": 5000, "job_memory_limit": 8192 * 1024**2}}
    if exclusive is not None:
        extra["exclusive"] = exclusive
    row = _probe_with_reply(monkeypatch, _ready(**extra))
    assert row["resource_profile"] == profile
