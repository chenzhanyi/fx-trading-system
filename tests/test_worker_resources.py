import json
import shutil
from types import SimpleNamespace
import ctypes
import subprocess
from pathlib import Path
import sys

import pytest

from fx.shadow import resources
from fx import remote_timeout
from fx.web import optimize_worker


def test_missing_policy_keeps_legacy_behavior(tmp_path, monkeypatch):
    monkeypatch.setattr(resources, "sys", type("S", (), {"executable": str(tmp_path / "runtime" / "python.exe"), "platform": "linux"})())
    assert resources.load_policy(tmp_path) == {"enabled": False}
    assert resources.configure_worker() is False


def test_policy_requires_explicit_boolean(tmp_path):
    (tmp_path / resources.POLICY_NAME).write_text(json.dumps({"enabled": "yes"}))
    try:
        resources.load_policy(tmp_path)
    except ValueError as exc:
        assert "enabled boolean" in str(exc)
    else:
        raise AssertionError("invalid policy accepted")


def test_enabled_policy_parses(tmp_path):
    (tmp_path / resources.POLICY_NAME).write_text('{"enabled":true}')
    assert resources.load_policy(tmp_path)["enabled"] is True


class FakeFunction:
    def __init__(self, fn): self.fn = fn
    def __call__(self, *args): return self.fn(*args)


def test_job_limits_priority_and_diagnostics(tmp_path, monkeypatch):
    seen = {}
    class Kernel: pass
    k = Kernel()
    k.CreateJobObjectW = FakeFunction(lambda *_: 123)
    def setinfo(_h, kind, ptr, size):
        seen[kind] = ctypes.string_at(ptr, size)
        return 1
    k.SetInformationJobObject = FakeFunction(setinfo)
    def query(_h, kind, ptr, _size, _needed):
        if kind == 9:
            # Extended information starts with the basic limit structure and IO counters;
            # JOB_MEMORY_LIMIT is the fourth pointer-sized field after those members.
            base = ctypes.cast(ptr, ctypes.c_void_p).value
            ctypes.c_uint32.from_address(base + 16).value = resources.JOB_OBJECT_LIMIT_JOB_MEMORY
            offset = 64 + 48 + ctypes.sizeof(ctypes.c_void_p)
            ctypes.c_size_t.from_address(base + offset).value = 1024**3
        else:
            ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint32 * 2)).contents[:] = (5, 500)
        return 1
    k.QueryInformationJobObject = FakeFunction(query)
    k.AssignProcessToJobObject = FakeFunction(lambda *_: 1)
    k.GetCurrentProcess = FakeFunction(lambda: 456)
    k.SetPriorityClass = FakeFunction(lambda _p, priority: seen.setdefault("priority", priority) == priority)
    k.GetPriorityClass = FakeFunction(lambda *_: 0x40)
    k.CloseHandle = FakeFunction(lambda *_: 1)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: k, raising=False)
    resources._job_diagnostics.update(cpu_rate=None, cpu_flags=None, job_limit_flags=None,
                                      job_memory_limit=None, priority_class=None)
    h = resources._create_job()
    assert h == 123
    assert seen["priority"] == 0x40
    assert resources.diagnostics()["priority_class"] == 0x40
    assert resources.diagnostics()["cpu_rate"] == 500
    assert resources.diagnostics()["cpu_flags"] == 5
    assert resources.diagnostics()["job_limit_flags"] == resources.JOB_OBJECT_LIMIT_JOB_MEMORY
    assert resources.diagnostics()["job_memory_limit"] == 1024**3
    assert int.from_bytes(seen[9][16:20], "little") == resources.JOB_OBJECT_LIMIT_JOB_MEMORY


def test_capacity_failure_is_fail_closed(tmp_path, monkeypatch):
    (tmp_path / resources.POLICY_NAME).write_text('{"enabled":true}')
    monkeypatch.setattr(resources, "runtime_root", lambda: tmp_path)
    monkeypatch.setattr(resources, "sys", SimpleNamespace(platform="win32", executable="python.exe"))
    monkeypatch.setattr(resources, "_check_capacity", lambda: (_ for _ in ()).throw(MemoryError("reserve")))
    monkeypatch.setattr(resources, "_job", None)
    try:
        resources.configure_worker()
    except MemoryError as exc:
        assert str(exc) == "reserve"
    else:
        raise AssertionError("capacity failure did not stop worker")


def test_busy_mutex_fails_fast_and_closes_handle(tmp_path, monkeypatch):
    (tmp_path / resources.POLICY_NAME).write_text('{"enabled":true}')
    monkeypatch.setattr(resources, "runtime_root", lambda: tmp_path)
    monkeypatch.setattr(resources, "sys", SimpleNamespace(platform="win32", executable="python.exe"))
    monkeypatch.setattr(resources, "configure_worker", lambda: True)
    monkeypatch.setattr(resources, "_check_capacity", lambda: None)
    closed = []
    class Kernel: pass
    k = Kernel()
    k.CreateMutexW = FakeFunction(lambda *_: 12)
    k.WaitForSingleObject = FakeFunction(lambda *_: 0x102)
    k.CloseHandle = FakeFunction(lambda h: closed.append(h) or 1)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: k, raising=False)
    try:
        resources.ComputeSlot().__enter__()
    except MemoryError as exc:
        assert "busy" in str(exc)
    else:
        raise AssertionError("busy mutex did not fail")
    assert closed == [12]


def test_deploy_script_preserves_local_policy():
    script = Path(__file__).parents[1] / "src/fx/shadow/deploy.py"
    assert "Copy-Item -LiteralPath (Join-Path $root 'resource-policy.json')" in script.read_text()


def test_optimization_without_policy_keeps_legacy_memory_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(optimize_worker, "_load_resource_controls", lambda: None)
    called = []
    monkeypatch.setattr(optimize_worker, "require_memory", lambda: called.append("legacy"))
    monkeypatch.setattr(optimize_worker, "_execute_compute", lambda path: {"manifest": str(path)})
    assert optimize_worker.execute(tmp_path / "manifest.json")["manifest"].endswith("manifest.json")
    assert called == ["legacy"]


def test_optimization_rejects_malformed_local_policy(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (tmp_path / resources.POLICY_NAME).write_text('{"enabled":"yes"}')
    monkeypatch.setattr(optimize_worker, "sys", SimpleNamespace(platform="win32", executable=str(runtime / "python.exe")))
    try:
        optimize_worker._resource_policy_enabled(None)
    except ValueError as exc:
        assert "enabled boolean" in str(exc)
    else:
        raise AssertionError("malformed local policy bypassed")


def test_optimization_uses_effective_client_limits(tmp_path, monkeypatch):
    from contextlib import nullcontext

    (tmp_path / resources.POLICY_NAME).write_text('{"enabled":false}')
    (tmp_path / resources.WORKSTATION_NAME).write_text('{"cpu_percent":7,"memory_mib":1536}')
    monkeypatch.setattr(resources, "runtime_root", lambda: tmp_path)
    monkeypatch.setattr(optimize_worker, "_load_resource_controls", lambda: resources)
    applied = []
    monkeypatch.setattr(resources, "configure_worker", lambda: applied.append(resources.load_policy()))
    monkeypatch.setattr(resources, "ComputeSlot", nullcontext)
    monkeypatch.setattr(optimize_worker, "_execute_compute", lambda _: {"run_id": "custom"})
    result = optimize_worker.execute(tmp_path / "manifest.json")
    assert result["run_id"] == "custom"
    assert result["worker_context"]["resource_policy"] == {
        "enabled": True, "cpu_percent": 7, "memory_mib": 1536, "process_memory_mib": 2048}
    assert applied == [{"enabled": True, "cpu_percent": 7, "memory_mib": 1536}]


def test_optimization_resource_load_does_not_preimport_installed_fx(tmp_path):
    runtime_root = tmp_path / "runtime-root"
    (runtime_root / "runtime").mkdir(parents=True)
    resource_path = runtime_root / "src/fx/shadow/resources.py"
    resource_path.parent.mkdir(parents=True)
    resource_path.write_text("marker = 'resources-only'\n")
    staged = tmp_path / "staged"
    fx_dir = staged / "src/fx"
    fx_dir.mkdir(parents=True)
    (fx_dir / "__init__.py").write_text("")
    cli_path = fx_dir / "cli.py"
    cli_path.write_text("staged_marker = True\n")
    worker_path = Path(optimize_worker.__file__).resolve()
    script = r'''
import importlib.util, pathlib, sys
sys.executable = sys.argv[1]
worker_path, staged_src = pathlib.Path(sys.argv[2]), sys.argv[3]
spec = importlib.util.spec_from_file_location("isolated_optimize_worker", worker_path)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
assert worker._load_resource_controls().marker == "resources-only"
assert "fx" not in sys.modules
sys.path.insert(0, staged_src)
import fx.cli
assert pathlib.Path(fx.cli.__file__).resolve() == pathlib.Path(staged_src, "fx", "cli.py").resolve()
'''
    result = subprocess.run([sys.executable, "-c", script,
                             str(runtime_root / "runtime/python.exe"), str(worker_path),
                             str(staged / "src")], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


GIB = 1024**3


def _windows(monkeypatch, tmp_path, memory, *, enabled=True):
    (tmp_path / resources.POLICY_NAME).write_text(json.dumps({"enabled": enabled}))
    monkeypatch.setattr(resources, "runtime_root", lambda: tmp_path)
    monkeypatch.setattr(resources, "sys", SimpleNamespace(platform="win32", executable="python.exe"))
    monkeypatch.setattr(resources, "_policy_enabled", None)
    monkeypatch.setattr(resources, "memory_status", lambda: memory)


@pytest.mark.parametrize("memory,ok,reason", [
    ((9 * GIB, 5 * GIB), True, None),
    ((9 * GIB, 3 * GIB), False, "commit_low"),
    ((7 * GIB, 5 * GIB), False, "physical_low"),
    (None, False, "memory_api_failed"),
])
def test_light_profile_admission_matches_compute_start(tmp_path, monkeypatch, memory, ok, reason):
    _windows(monkeypatch, tmp_path, memory)
    verdict = resources.admission()
    assert verdict == {"ok": ok, "reason": reason,
                       "physical_available_bytes": memory and memory[0],
                       "commit_available_bytes": memory and memory[1],
                       "required_physical_bytes": 8 * GIB, "required_commit_bytes": 4 * GIB}
    if ok:
        resources._check_capacity()
    else:
        with pytest.raises(MemoryError) as raised:
            resources._check_capacity()
        # optimize_remote maps this exact prefix to the operator message.
        assert str(raised.value).startswith("resource policy requires at least 8 GiB free physical and 4 GiB free commit")


def test_general_profile_admission_keeps_one_gib_commit(tmp_path, monkeypatch):
    _windows(monkeypatch, tmp_path, (0, 2 * GIB), enabled=False)
    assert resources.admission()["ok"] is True
    assert resources.admission()["required_commit_bytes"] == 1024**3
    _windows(monkeypatch, tmp_path, (16 * GIB, 512 * 1024**2), enabled=False)
    assert resources.admission()["reason"] == "commit_low"
    with pytest.raises(MemoryError, match="剩餘 512 MiB"):
        resources.require_admission()


def test_memory_status_reports_api_failure(monkeypatch):
    class Kernel: pass
    k = Kernel()
    k.GlobalMemoryStatusEx = FakeFunction(lambda *_: 0)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: k, raising=False)
    assert resources.memory_status() is None
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no kernel32")), raising=False)
    assert resources.memory_status() is None


def test_optimization_without_policy_uses_shared_admission(tmp_path, monkeypatch):
    _windows(monkeypatch, tmp_path, (16 * GIB, 256 * 1024**2), enabled=False)
    monkeypatch.setattr(optimize_worker, "_load_resource_controls", lambda: resources)
    monkeypatch.setattr(optimize_worker, "require_memory", lambda: pytest.fail("legacy guard used"))
    monkeypatch.setattr(optimize_worker, "_execute_compute", lambda _: pytest.fail("computed without admission"))
    with pytest.raises(MemoryError, match="剩餘 256 MiB"):
        optimize_worker.execute(tmp_path / "manifest.json")


def _ping_main(monkeypatch, request):
    import io
    from fx.shadow import worker
    stdin = io.TextIOWrapper(io.BytesIO((json.dumps(request) + "\n").encode()), encoding="utf-8")
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    monkeypatch.setattr(worker.sys, "stdin", stdin)
    monkeypatch.setattr(worker.sys, "stdout", stdout)
    worker.main()
    stdout.flush()
    return json.loads(stdout.buffer.getvalue().decode())


def test_ping_reports_admission_without_compute_slot(tmp_path, monkeypatch):
    _windows(monkeypatch, tmp_path, (9 * GIB, 3 * GIB), enabled=False)
    monkeypatch.setattr(resources, "configure_worker", lambda: False)
    monkeypatch.setattr(resources, "ComputeSlot", lambda: pytest.fail("probe took the compute slot"))
    from fx.shadow import worker
    monkeypatch.setattr(worker, "configure_worker", lambda: False)
    reply = _ping_main(monkeypatch, {"op": "ping"})
    assert reply["ok"] is True and reply["admission"]["ok"] is True
    assert reply["admission"]["required_commit_bytes"] == 1024**3


def test_failed_light_ping_still_carries_admission(tmp_path, monkeypatch):
    _windows(monkeypatch, tmp_path, (2 * GIB, 5 * GIB))
    from fx.shadow import worker
    monkeypatch.setattr(worker, "configure_worker", resources._check_capacity)
    reply = _ping_main(monkeypatch, {"op": "ping"})
    assert reply["ok"] is False and reply["error"].startswith("MemoryError: resource policy requires")
    assert reply["admission"]["reason"] == "physical_low"


def _screen_main(tmp_path, monkeypatch, capsys):
    manifest = tmp_path / "job" / "manifest.json"
    manifest.parent.mkdir()
    manifest.write_text("{}")
    rc = optimize_worker.main([str(manifest), "--screen-manifest-sha256", "0" * 64])
    lines = capsys.readouterr().out.strip().splitlines()
    return rc, json.loads(lines[-1])


@pytest.mark.parametrize("memory,enabled,reason,text", [
    ((16 * GIB, 256 * 1024**2), False, "commit_low", "Windows 可提交記憶體剩餘 256 MiB"),
    (None, False, "memory_api_failed", "Windows 可提交記憶體無法讀取"),
    ((7 * GIB, 5 * GIB), True, "physical_low", "resource policy requires at least 8 GiB"),
])
def test_worker_reports_explicit_pre_start_refusal_code(tmp_path, monkeypatch, capsys, memory, enabled, reason, text):
    _windows(monkeypatch, tmp_path, memory, enabled=enabled)
    monkeypatch.setattr(resources, "_create_job", lambda *a: pytest.fail("job created after refusal"))
    monkeypatch.setattr(optimize_worker, "_load_resource_controls", lambda: resources)
    monkeypatch.setattr(optimize_worker, "_execute_screen_compute", lambda *a: pytest.fail("computed after refusal"))
    rc, reply = _screen_main(tmp_path, monkeypatch, capsys)
    assert rc == 1 and reply["kind"] == "admission_refused" and reply["reason"] == reason
    assert reply["error"].startswith(text)                    # human message unchanged


def test_worker_classifies_older_resources_module_and_keeps_compute_oom(tmp_path, monkeypatch, capsys):
    class Busy:
        def __enter__(self):
            raise MemoryError("Windows worker compute slot is busy")   # older module: no reason attribute

        def __exit__(self, *_):
            return False

    legacy = SimpleNamespace(load_policy=lambda: {"enabled": True}, configure_worker=lambda: True, ComputeSlot=Busy)
    monkeypatch.setattr(optimize_worker, "_load_resource_controls", lambda: legacy)
    monkeypatch.setattr(optimize_worker, "_execute_screen_compute", lambda *a: pytest.fail("computed while busy"))
    rc, reply = _screen_main(tmp_path, monkeypatch, capsys)
    assert (rc, reply["kind"], reply["reason"]) == (1, "admission_refused", "slot_busy")

    free = SimpleNamespace(load_policy=lambda: {"enabled": False}, require_admission=lambda enabled: {"ok": True})

    def compute(*args):
        raise MemoryError("Windows 可提交記憶體剩餘 10 MiB")      # raised by the backtest itself

    monkeypatch.setattr(optimize_worker, "_load_resource_controls", lambda: free)
    monkeypatch.setattr(optimize_worker, "_execute_screen_compute", compute)
    shutil.rmtree(tmp_path / "job")
    rc, reply = _screen_main(tmp_path, monkeypatch, capsys)
    assert (rc, reply["kind"]) == (1, "out_of_memory") and "reason" not in reply


def _fake_cap_kernel(seen, *, assign_ok=1, stored_limit=None):
    class Kernel: pass
    k = Kernel()
    k.CreateJobObjectW = FakeFunction(lambda *_: 321)
    def setinfo(_h, kind, ptr, size):
        seen.setdefault("set", []).append((kind, ctypes.string_at(ptr, size)))
        return 1
    k.SetInformationJobObject = FakeFunction(setinfo)
    def query(_h, kind, ptr, _size, _needed):
        base = ctypes.cast(ptr, ctypes.c_void_p).value
        ctypes.c_uint32.from_address(base + 16).value = resources.JOB_OBJECT_LIMIT_PROCESS_MEMORY
        ctypes.c_size_t.from_address(base + 64 + 48).value = stored_limit or 2048 * 1024**2
        return 1
    k.QueryInformationJobObject = FakeFunction(query)
    k.AssignProcessToJobObject = FakeFunction(lambda *_: assign_ok)
    k.GetCurrentProcess = FakeFunction(lambda: 456)
    k.SetPriorityClass = FakeFunction(lambda *_: pytest.fail("priority changed in general profile"))
    k.CloseHandle = FakeFunction(lambda h: seen.setdefault("closed", []).append(h) or 1)
    return k


def _general_win(monkeypatch, tmp_path, settings=None):
    (tmp_path / resources.POLICY_NAME).write_text('{"enabled":false}')
    if settings is not None:
        (tmp_path / resources.WORKSTATION_NAME).write_text(json.dumps(settings))
    monkeypatch.setattr(resources, "runtime_root", lambda: tmp_path)
    monkeypatch.setattr(resources, "sys", SimpleNamespace(platform="win32", executable="python.exe"))
    for name, value in (("_policy_enabled", None), ("_job", None), ("_process_cap_job", None), ("_process_cap_bytes", None)):
        monkeypatch.setattr(resources, name, value)


def test_general_profile_gets_process_memory_cap_without_cpu_cap_or_slot(tmp_path, monkeypatch):
    _general_win(monkeypatch, tmp_path)
    seen = {}
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: _fake_cap_kernel(seen), raising=False)
    monkeypatch.setattr(resources, "_job_diagnostics", dict(resources._job_diagnostics))
    assert resources.configure_worker() is False  # light profile not applied
    kinds = [kind for kind, _ in seen["set"]]
    assert kinds == [9]  # extended limits only; no CPU rate control (15)
    blob = seen["set"][0][1]
    assert int.from_bytes(blob[16:20], "little") == resources.JOB_OBJECT_LIMIT_PROCESS_MEMORY
    assert resources.process_memory_limit_bytes() == 2048 * 1024**2
    assert resources.diagnostics()["process_memory_limit"] == 2048 * 1024**2
    assert resources.configure_worker() is False and len(seen["set"]) == 1  # idempotent
    slot = resources.ComputeSlot()
    slot.__enter__()
    assert slot.handle is None  # no single-slot mutex


def test_process_memory_cap_value_comes_from_workstation_settings(tmp_path, monkeypatch):
    _general_win(monkeypatch, tmp_path, {"process_memory_mib": 3072})
    seen = {}
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: _fake_cap_kernel(seen, stored_limit=3072 * 1024**2), raising=False)
    monkeypatch.setattr(resources, "_job_diagnostics", dict(resources._job_diagnostics))
    assert resources.configure_process_cap() == 3072 * 1024**2


@pytest.mark.parametrize("value", [100, 70000, "2048", True, 2048.0])
def test_process_memory_cap_value_is_validated(tmp_path, value):
    (tmp_path / resources.WORKSTATION_NAME).write_text(json.dumps({"process_memory_mib": value}))
    with pytest.raises(ValueError, match="process_memory_mib"):
        resources.load_settings(tmp_path)


def test_process_memory_cap_failure_is_fail_closed(tmp_path, monkeypatch):
    _general_win(monkeypatch, tmp_path)
    seen = {}
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: _fake_cap_kernel(seen, assign_ok=0), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda code=0: OSError("assign failed"), raising=False)
    with pytest.raises(OSError, match="assign failed"):
        resources.configure_worker()
    assert seen["closed"] == [321] and resources._process_cap_job is None


def test_process_memory_cap_is_noop_off_windows_and_in_light_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(resources, "_process_cap_job", None)
    monkeypatch.setattr(resources, "_create_process_cap_job", lambda *_: pytest.fail("job created"))
    monkeypatch.setattr(resources, "sys", SimpleNamespace(platform="linux", executable="python"))
    assert resources.configure_process_cap() is None and resources.total_physical_bytes() is None
    (tmp_path / resources.POLICY_NAME).write_text('{"enabled":true}')
    monkeypatch.setattr(resources, "runtime_root", lambda: tmp_path)
    monkeypatch.setattr(resources, "sys", SimpleNamespace(platform="win32", executable="python.exe"))
    assert resources.configure_process_cap() is None


def test_total_physical_bytes_reads_global_memory_status(monkeypatch):
    class Fn:
        argtypes = restype = None
        def __call__(self, ref):
            ref._obj.total_physical = 16 * GIB
            return 1
    k = SimpleNamespace(GlobalMemoryStatusEx=Fn())
    monkeypatch.setattr(resources, "sys", SimpleNamespace(platform="win32", executable="python.exe"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: k, raising=False)
    assert resources.total_physical_bytes() == 16 * GIB


def test_optimization_general_profile_applies_process_cap_after_admission(tmp_path, monkeypatch):
    _windows(monkeypatch, tmp_path, (16 * GIB, 8 * GIB), enabled=False)
    monkeypatch.setattr(optimize_worker, "_load_resource_controls", lambda: resources)
    order = []
    monkeypatch.setattr(resources, "configure_process_cap", lambda: order.append("cap"))
    monkeypatch.setattr(resources, "ComputeSlot", lambda: pytest.fail("slot taken in general profile"))
    monkeypatch.setattr(optimize_worker, "_execute_compute", lambda _: order.append("compute") or {"ok": 1})
    result = optimize_worker.execute(tmp_path / "manifest.json")
    assert result["ok"] == 1
    assert result["worker_context"]["resource_policy"] == {
        "enabled": False, "cpu_percent": None, "memory_mib": None, "process_memory_mib": 2048}
    assert order == ["cap", "compute"]


def test_runtime_context_uses_default_cache_path_when_settings_are_missing(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    workspace = tmp_path / "jobs" / "screen-example"
    (workspace / "cache").mkdir(parents=True)
    monkeypatch.setattr(optimize_worker, "sys", SimpleNamespace(executable=str(runtime / "python.exe")))
    monkeypatch.setattr(resources, "runtime_root", lambda: tmp_path)
    monkeypatch.setattr(optimize_worker, "_load_resource_controls", lambda: resources)

    context = optimize_worker.runtime_context(workspace=workspace)

    assert context["data_path"] == str((tmp_path / "cache").resolve())
    assert remote_timeout.context_identity("windows-mt4", context) is not None


def test_runtime_context_preserves_explicit_external_data_path(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    external = tmp_path.parent / f"{tmp_path.name}-external-cache"
    (tmp_path / resources.WORKSTATION_NAME).write_text(json.dumps({"data_dir": str(external)}))
    workspace = tmp_path / "jobs" / "screen-example"
    (workspace / "cache").mkdir(parents=True)
    monkeypatch.setattr(optimize_worker, "sys", SimpleNamespace(executable=str(runtime / "python.exe")))
    monkeypatch.setattr(resources, "runtime_root", lambda: tmp_path)
    monkeypatch.setattr(optimize_worker, "_load_resource_controls", lambda: resources)

    context = optimize_worker.runtime_context(workspace=workspace)

    assert context["data_path"] == str(external.resolve())
    assert remote_timeout.context_identity("windows-mt4", context) is not None


def test_runtime_context_preflight_and_worker_identity_are_consistent(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    workspace = tmp_path
    job = workspace / "jobs" / "screen-example"
    job.mkdir(parents=True)
    manifest = job / "manifest.json"
    manifest.write_text("{}")
    monkeypatch.setattr(optimize_worker, "sys", SimpleNamespace(executable=str(runtime / "python.exe")))
    monkeypatch.setattr(resources, "runtime_root", lambda: tmp_path)
    monkeypatch.setattr(optimize_worker, "_load_resource_controls", lambda: resources)
    monkeypatch.setattr(optimize_worker, "_execute_compute", lambda _: {"ok": True})

    preflight_context = optimize_worker.runtime_context(workspace=workspace)
    worker_result = optimize_worker._with_resources(optimize_worker._execute_compute, manifest)
    worker_context = worker_result["worker_context"]

    preflight_identity = remote_timeout.context_identity("windows-mt4", preflight_context)
    worker_identity = remote_timeout.context_identity("windows-mt4", worker_context)
    assert preflight_identity is not None
    assert worker_identity == preflight_identity


def test_ping_reports_total_physical_and_process_limit(tmp_path, monkeypatch):
    _windows(monkeypatch, tmp_path, (9 * GIB, 3 * GIB), enabled=False)
    monkeypatch.setattr(resources, "total_physical_bytes", lambda: 16 * GIB)
    monkeypatch.setattr(resources, "_process_cap_bytes", 2048 * 1024**2)
    from fx.shadow import worker
    monkeypatch.setattr(worker, "configure_worker", lambda: False)
    reply = _ping_main(monkeypatch, {"op": "ping"})
    assert reply["total_physical_bytes"] == 16 * GIB
    assert reply["process_memory_limit_bytes"] == 2048 * 1024**2
    assert reply["admission"]["physical_available_bytes"] == 9 * GIB
    assert reply["admission"]["commit_available_bytes"] == 3 * GIB


def test_exclusive_flag_is_optional_and_validated(tmp_path):
    import json
    (tmp_path / "resource-policy.json").write_text('{"enabled": true}', encoding="utf-8")
    assert "exclusive" not in resources.load_policy(tmp_path)            # 沒寫 ⟹ 讀取方預設獨佔
    (tmp_path / "workstation.json").write_text(json.dumps({"cpu_percent": 50, "memory_mib": 8192, "exclusive": False}), encoding="utf-8")
    assert resources.load_policy(tmp_path)["exclusive"] is False
    (tmp_path / "workstation.json").write_text(json.dumps({"exclusive": "no"}), encoding="utf-8")
    with pytest.raises(ValueError):
        resources.load_policy(tmp_path)


def test_cot_seed_bundle_matches_readiness_scope(tmp_path):
    """種子內容＝現行資格清單用到的快照＋即時資料＋前置資料＋CURRENT.json，不含發布證據原件。"""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import cot_seed_worker
    from fx.data import config
    root = config.cot_data_dir()
    if not (root / "CURRENT.json").is_file():
        pytest.skip("本機沒有 COT 資料")
    rels = {p.relative_to(root).parts[0] for p in cot_seed_worker.required_paths(root)}
    assert "release-evidence" not in rels and "official-originals" not in rels
    assert {"snapshots", "live", "CURRENT.json"} <= rels
