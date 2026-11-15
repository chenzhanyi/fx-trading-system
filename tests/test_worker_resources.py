import json
from types import SimpleNamespace
import ctypes
import subprocess
from pathlib import Path
import sys

from fx.shadow import resources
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
    assert optimize_worker.execute(tmp_path / "manifest.json") == {"run_id": "custom"}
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
