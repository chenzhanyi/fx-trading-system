"""Local-only resource guard for Windows worker processes.

An absent resource-policy.json deliberately preserves legacy behavior.
"""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import sys
import threading

POLICY_NAME = "resource-policy.json"
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x00000001
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x00000004
IDLE_PRIORITY_CLASS = 0x00000040
_job = None
_mutex_handle = None
_thread_lock = threading.Lock()


def runtime_root() -> Path:
    return Path(sys.executable).resolve().parent.parent


def load_policy(root: Path | None = None) -> dict:
    path = (root or runtime_root()) / POLICY_NAME
    if not path.exists():
        return {"enabled": False}
    policy = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(policy, dict) or not isinstance(policy.get("enabled"), bool):
        raise ValueError("resource-policy.json must contain an enabled boolean")
    return policy


def configure_worker() -> bool:
    """Set numerical thread caps and configure Windows limits if policy is enabled."""
    global _job
    policy = load_policy()
    if not policy.get("enabled") or sys.platform != "win32":
        return False
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "BLIS_NUM_THREADS"):
        os.environ[name] = "1"
    with _thread_lock:
        if _job is not None:
            return True
        _check_capacity()
        _job = _create_job()
        return True


def check_capacity_if_enabled() -> None:
    if sys.platform == "win32" and load_policy().get("enabled"):
        _check_capacity()


def _check_capacity() -> None:
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    ("total_physical", ctypes.c_uint64), ("free_physical", ctypes.c_uint64),
                    ("total_page", ctypes.c_uint64), ("free_page", ctypes.c_uint64),
                    ("total_virtual", ctypes.c_uint64), ("free_virtual", ctypes.c_uint64),
                    ("extended_virtual", ctypes.c_uint64)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = kernel.GlobalMemoryStatusEx
    fn.argtypes = [ctypes.POINTER(Status)]; fn.restype = ctypes.c_int
    s = Status(); s.length = ctypes.sizeof(s)
    if not fn(ctypes.byref(s)) or s.free_physical < 8 * 1024**3 or s.free_page < 4 * 1024**3:
        raise MemoryError("resource policy requires at least 8 GiB free physical and 4 GiB free commit; metrics unavailable or reserve is insufficient")


def _create_job():
    class Basic(ctypes.Structure):
        _fields_ = [("per_process_user_time_limit", ctypes.c_int64), ("per_job_user_time_limit", ctypes.c_int64),
                    ("limit_flags", ctypes.c_uint32), ("minimum_working_set_size", ctypes.c_size_t),
                    ("maximum_working_set_size", ctypes.c_size_t), ("active_process_limit", ctypes.c_uint32),
                    ("affinity", ctypes.c_size_t), ("priority_class", ctypes.c_uint32), ("scheduling_class", ctypes.c_uint32)]
    class Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("read_operation_count", "write_operation_count", "other_operation_count", "read_transfer_count", "write_transfer_count", "other_transfer_count")]
    class Extended(ctypes.Structure):
        _fields_ = [("basic_limit_information", Basic), ("io_info", Io), ("process_memory_limit", ctypes.c_size_t), ("job_memory_limit", ctypes.c_size_t), ("peak_process_memory_used", ctypes.c_size_t), ("peak_job_memory_used", ctypes.c_size_t)]
    class Cpu(ctypes.Structure):
        _fields_ = [("control_flags", ctypes.c_uint32), ("cpu_rate", ctypes.c_uint32)]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    create = k.CreateJobObjectW; create.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]; create.restype = ctypes.c_void_p
    setinfo = k.SetInformationJobObject; setinfo.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]; setinfo.restype = ctypes.c_int
    query = k.QueryInformationJobObject; query.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]; query.restype = ctypes.c_int
    assign = k.AssignProcessToJobObject; assign.argtypes = [ctypes.c_void_p, ctypes.c_void_p]; assign.restype = ctypes.c_int
    getcur = k.GetCurrentProcess; getcur.argtypes = []; getcur.restype = ctypes.c_void_p
    setpriority = k.SetPriorityClass; setpriority.argtypes = [ctypes.c_void_p, ctypes.c_uint32]; setpriority.restype = ctypes.c_int
    getpriority = k.GetPriorityClass; getpriority.argtypes = [ctypes.c_void_p]; getpriority.restype = ctypes.c_uint32
    close = k.CloseHandle; close.argtypes = [ctypes.c_void_p]; close.restype = ctypes.c_int
    h = create(None, None)
    if not h: raise ctypes.WinError(ctypes.get_last_error())
    try:
        ext = Extended(); ext.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_JOB_MEMORY; ext.job_memory_limit = 1024**3
        cpu = Cpu(JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP, 500)
        if not setinfo(h, 9, ctypes.byref(ext), ctypes.sizeof(ext)) or not setinfo(h, 15, ctypes.byref(cpu), ctypes.sizeof(cpu)) or not assign(h, getcur()):
            raise ctypes.WinError(ctypes.get_last_error())
        if not setpriority(getcur(), IDLE_PRIORITY_CLASS):
            raise ctypes.WinError(ctypes.get_last_error())
        actual_ext = Extended(); actual_cpu = Cpu()
        if not query(h, 9, ctypes.byref(actual_ext), ctypes.sizeof(actual_ext), None) or not query(h, 15, ctypes.byref(actual_cpu), ctypes.sizeof(actual_cpu), None):
            raise ctypes.WinError(ctypes.get_last_error())
        priority = getpriority(getcur())
        _job_diagnostics.update(cpu_rate=actual_cpu.cpu_rate, cpu_flags=actual_cpu.control_flags,
                                job_limit_flags=actual_ext.basic_limit_information.limit_flags,
                                job_memory_limit=actual_ext.job_memory_limit, priority_class=priority)
        if (actual_cpu.cpu_rate != 500 or actual_cpu.control_flags & 0x5 != 0x5
                or actual_ext.basic_limit_information.limit_flags & JOB_OBJECT_LIMIT_JOB_MEMORY != JOB_OBJECT_LIMIT_JOB_MEMORY
                or actual_ext.job_memory_limit != 1024**3 or priority != 0x40):
            raise RuntimeError("Windows worker idle priority class could not be verified")
        return h
    except Exception:
        close(h); raise


_job_diagnostics = {"cpu_rate": None, "cpu_flags": None, "job_limit_flags": None, "job_memory_limit": None, "priority_class": None}


def diagnostics() -> dict:
    return {"cpu_rate": _job_diagnostics["cpu_rate"],
            "cpu_flags": _job_diagnostics["cpu_flags"],
            "job_limit_flags": _job_diagnostics["job_limit_flags"],
            "job_memory_limit": _job_diagnostics["job_memory_limit"],
            "priority_class": _job_diagnostics["priority_class"]}


class ComputeSlot:
    """Cross-process named mutex held for a bounded compute operation."""
    def __init__(self): self.handle = None
    def __enter__(self):
        configure_worker()
        policy = load_policy()
        if not policy.get("enabled") or sys.platform != "win32": return self
        check_capacity_if_enabled()
        import hashlib
        root = str(runtime_root()).casefold().encode()
        name = "Global\\FxWorkerCompute-" + hashlib.sha256(root).hexdigest()[:24]
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        create = k.CreateMutexW; create.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]; create.restype = ctypes.c_void_p
        wait = k.WaitForSingleObject; wait.argtypes = [ctypes.c_void_p, ctypes.c_uint32]; wait.restype = ctypes.c_uint32
        self.handle = create(None, False, name)
        if not self.handle: raise ctypes.WinError(ctypes.get_last_error())
        result = wait(self.handle, 0)
        if result not in (0, 0x80):
            k.CloseHandle.argtypes = [ctypes.c_void_p]; k.CloseHandle.restype = ctypes.c_int
            k.CloseHandle(self.handle); self.handle = None
            if result == 0x102:
                raise MemoryError("Windows worker compute slot is busy")
            raise ctypes.WinError(ctypes.get_last_error())
        return self
    def __exit__(self, *_):
        if self.handle:
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.ReleaseMutex.argtypes = [ctypes.c_void_p]; k.ReleaseMutex.restype = ctypes.c_int
            k.ReleaseMutex(self.handle)
            k.CloseHandle.argtypes = [ctypes.c_void_p]; k.CloseHandle.restype = ctypes.c_int
            k.CloseHandle(self.handle)
            self.handle = None
