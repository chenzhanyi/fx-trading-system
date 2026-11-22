"""Local Windows worker resource guard and effective resource settings."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import sys
import threading

POLICY_NAME = "resource-policy.json"
WORKSTATION_NAME = "workstation.json"
DEFAULT_CPU_PERCENT = 5
DEFAULT_MEMORY_MIB = 1024
DEFAULT_PROCESS_MEMORY_MIB = 2048
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x00000001
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x00000004
IDLE_PRIORITY_CLASS = 0x00000040
LIGHT_PHYSICAL_BYTES = 8 * 1024**3
LIGHT_COMMIT_BYTES = 4 * 1024**3
MINIMUM_COMMIT_BYTES = 1024 * 1024**2
LIGHT_RESERVE_MESSAGE = ("resource policy requires at least 8 GiB free physical and 4 GiB free commit; "
                         "metrics unavailable or reserve is insufficient")
SLOT_BUSY_MESSAGE = "Windows worker compute slot is busy"
# Machine codes for a refusal raised before any compute starts.
ADMISSION_REASONS = ("slot_busy", "physical_low", "commit_low", "memory_api_failed")
_job = None
_process_cap_job = None
_process_cap_bytes = None
_policy_enabled = None
_mutex_handle = None
_thread_lock = threading.Lock()


def admission_refusal(reason: str, message: str) -> MemoryError:
    """A plain MemoryError (same type and text callers already report) carrying ``reason``.

    ``reason`` is one of ADMISSION_REASONS and marks the refusal as raised before any
    compute started.
    """
    error = MemoryError(message)
    error.reason = reason
    return error


def runtime_root() -> Path:
    return Path(sys.executable).resolve().parent.parent


def validate_limits(cpu_percent: int, memory_mib: int) -> None:
    if type(cpu_percent) is not int or not 1 <= cpu_percent <= 100:
        raise ValueError("CPU 上限須為 1 至 100 的整數百分比")
    if type(memory_mib) is not int or not 256 <= memory_mib <= 65536:
        raise ValueError("記憶體上限須為 256 至 65536 MiB 的整數")


def validate_process_memory_mib(value) -> int:
    if type(value) is not int or not 256 <= value <= 65536:
        raise ValueError("單進程記憶體上限（process_memory_mib）須為 256 至 65536 MiB 的整數")
    return value


def load_settings(root: Path) -> dict:
    try:
        settings = json.loads((root / WORKSTATION_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(settings, dict) or type(settings.get("accepting", True)) is not bool:
        raise ValueError("workstation.json 含有無效的接收狀態")
    if "data_dir" in settings and (not isinstance(settings["data_dir"], str) or not Path(settings["data_dir"]).is_absolute()):
        raise ValueError("workstation.json 的資料目錄須為絕對路徑")
    if "limits_enabled" in settings and type(settings["limits_enabled"]) is not bool:
        raise ValueError("workstation.json 含有無效的資源上限啟用狀態")
    if "cpu_percent" in settings or "memory_mib" in settings:
        validate_limits(settings.get("cpu_percent"), settings.get("memory_mib"))
    if "process_memory_mib" in settings:
        validate_process_memory_mib(settings["process_memory_mib"])
    if "exclusive" in settings and type(settings["exclusive"]) is not bool:
        raise ValueError("workstation.json 含有無效的獨佔運算位置設定")
    return settings


def load_policy(root: Path | None = None) -> dict:
    root = root or runtime_root()
    try:
        policy = json.loads((root / POLICY_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        policy = {"enabled": False}
    if not isinstance(policy, dict) or not isinstance(policy.get("enabled"), bool):
        raise ValueError("resource-policy.json must contain an enabled boolean")
    settings = load_settings(root)
    if "process_memory_mib" in policy:
        validate_process_memory_mib(policy["process_memory_mib"])
    if "process_memory_mib" in settings:
        policy = {**policy, "process_memory_mib": settings["process_memory_mib"]}
    if "cpu_percent" in settings:
        policy = {**policy, "enabled": True, "cpu_percent": settings["cpu_percent"],
                  "memory_mib": settings["memory_mib"]}
    # exclusive：啟用上限時是否同時只允許一項運算（具名互斥鎖）。預設 True（舊行為）；
    # 設為 False 時仍套 CPU／記憶體 Job 上限與記憶體餘量檢查，但影子與研究可以並行（2026-11-22）。
    out = {**policy, "enabled": settings.get("limits_enabled", policy["enabled"])}
    if "exclusive" in settings or "exclusive" in policy:      # 沒寫就不帶這個鍵，讀取方一律 .get("exclusive", True)
        exclusive = settings.get("exclusive", policy.get("exclusive"))
        if type(exclusive) is not bool:
            raise ValueError("resource-policy.json 的 exclusive 須為布林值")
        out["exclusive"] = exclusive
    return out


def configure_worker() -> bool:
    """Set numerical thread caps and configure Windows limits if policy is enabled."""
    global _job, _policy_enabled
    with _thread_lock:
        if _job is not None:
            return True
        if _policy_enabled is False:
            _apply_process_cap()
            return False
        policy = load_policy()
        if not policy.get("enabled") or sys.platform != "win32":
            if sys.platform == "win32":
                _policy_enabled = False
                _apply_process_cap(policy)
            return False
        for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "BLIS_NUM_THREADS"):
            os.environ[name] = "1"
        _check_capacity()
        _job = _create_job(policy.get("cpu_percent", DEFAULT_CPU_PERCENT),
                           policy.get("memory_mib", DEFAULT_MEMORY_MIB))
        _policy_enabled = True
        return True


def configure_process_cap() -> int | None:
    """General profile: cap this process's memory (no CPU cap, no slot, no priority change).

    Returns the effective limit in bytes, or None when not on Windows. The light profile
    already has its own job limit, so it is left alone (returns None). Fail-closed like the
    light path: if the Job object cannot be created, assigned or verified the error
    propagates and the worker refuses to compute. Idempotent per process.
    """
    with _thread_lock:
        if sys.platform != "win32" or _job is not None:
            return None
        policy = load_policy()
        if policy.get("enabled"):
            return None
        return _apply_process_cap(policy)


def _apply_process_cap(policy: dict | None = None) -> int | None:
    # Caller may hold _thread_lock; this function never takes it.
    global _process_cap_job, _process_cap_bytes
    if sys.platform != "win32" or _job is not None:
        return None
    if _process_cap_job is not None:
        return _process_cap_bytes
    if policy is None:
        policy = load_policy()
    mib = policy.get("process_memory_mib", DEFAULT_PROCESS_MEMORY_MIB)
    _process_cap_job = _create_process_cap_job(mib)
    _process_cap_bytes = mib * 1024**2
    return _process_cap_bytes


def check_capacity_if_enabled() -> None:
    enabled = _policy_enabled
    if sys.platform == "win32" and (load_policy().get("enabled") if enabled is None else enabled):
        _check_capacity()


def _check_capacity() -> None:
    require_admission(True)


def memory_status() -> tuple[int, int] | None:
    """Return (available physical, available commit) bytes, or None if Windows cannot report them."""
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    ("total_physical", ctypes.c_uint64), ("free_physical", ctypes.c_uint64),
                    ("total_page", ctypes.c_uint64), ("free_page", ctypes.c_uint64),
                    ("total_virtual", ctypes.c_uint64), ("free_virtual", ctypes.c_uint64),
                    ("extended_virtual", ctypes.c_uint64)]
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        fn = kernel.GlobalMemoryStatusEx
        fn.argtypes = [ctypes.POINTER(Status)]; fn.restype = ctypes.c_int
        s = Status(); s.length = ctypes.sizeof(s)
        if not fn(ctypes.byref(s)):
            return None
    except (OSError, AttributeError):
        return None
    return int(s.free_physical), int(s.free_page)


def total_physical_bytes() -> int | None:
    """Installed physical memory (GlobalMemoryStatusEx ullTotalPhys); None off Windows or on failure."""
    if sys.platform != "win32":
        return None
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    ("total_physical", ctypes.c_uint64), ("free_physical", ctypes.c_uint64),
                    ("total_page", ctypes.c_uint64), ("free_page", ctypes.c_uint64),
                    ("total_virtual", ctypes.c_uint64), ("free_virtual", ctypes.c_uint64),
                    ("extended_virtual", ctypes.c_uint64)]
    try:
        fn = ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx
        fn.argtypes = [ctypes.POINTER(Status)]; fn.restype = ctypes.c_int
        s = Status(); s.length = ctypes.sizeof(s)
        if not fn(ctypes.byref(s)):
            return None
    except (OSError, AttributeError):
        return None
    return int(s.total_physical)


def _policy_is_enabled() -> bool:
    enabled = _policy_enabled
    return bool(load_policy().get("enabled")) if enabled is None else enabled


def admission(enabled: bool | None = None) -> dict:
    """Memory admission verdict shared by compute start and the controller probe.

    ``enabled`` selects the light profile (8 GiB physical + 4 GiB commit); otherwise
    the general 1 GiB commit reserve applies. Missing metrics fail closed.
    """
    if enabled is None:
        enabled = _policy_is_enabled()
    result = {"ok": True, "reason": None, "physical_available_bytes": None, "commit_available_bytes": None,
              "required_physical_bytes": LIGHT_PHYSICAL_BYTES if enabled else 0,
              "required_commit_bytes": LIGHT_COMMIT_BYTES if enabled else MINIMUM_COMMIT_BYTES}
    if sys.platform != "win32":
        return result
    status = memory_status()
    if status is None:
        return {**result, "ok": False, "reason": "memory_api_failed"}
    physical, commit = status
    result.update(physical_available_bytes=physical, commit_available_bytes=commit)
    if physical < result["required_physical_bytes"]:
        result.update(ok=False, reason="physical_low")
    elif commit < result["required_commit_bytes"]:
        result.update(ok=False, reason="commit_low")
    return result


def require_admission(enabled: bool | None = None) -> dict:
    """Raise MemoryError with the established worker messages when admission fails."""
    if enabled is None:
        enabled = _policy_is_enabled()
    result = admission(enabled)
    if result["ok"]:
        return result
    reason = result["reason"] if result["reason"] in ADMISSION_REASONS else "memory_api_failed"
    if enabled:
        raise admission_refusal(reason, LIGHT_RESERVE_MESSAGE)
    commit = result["commit_available_bytes"]
    if commit is None:
        raise admission_refusal(reason, "Windows 可提交記憶體無法讀取，調優需要至少 1024 MiB 的餘量。")
    raise admission_refusal(reason, f"Windows 可提交記憶體剩餘 {commit // (1024 * 1024)} MiB，"
                                   "調優需要至少 1024 MiB 的餘量。")


def _create_job(cpu_percent=DEFAULT_CPU_PERCENT, memory_mib=DEFAULT_MEMORY_MIB):
    validate_limits(cpu_percent, memory_mib)
    cpu_rate = cpu_percent * 100
    memory_limit = memory_mib * 1024**2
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
        ext = Extended()
        ext.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_JOB_MEMORY
        ext.job_memory_limit = memory_limit
        cpu = Cpu(JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP, cpu_rate)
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
        if (actual_cpu.cpu_rate != cpu_rate or actual_cpu.control_flags & 0x5 != 0x5
                or actual_ext.basic_limit_information.limit_flags & JOB_OBJECT_LIMIT_JOB_MEMORY != JOB_OBJECT_LIMIT_JOB_MEMORY
                or actual_ext.job_memory_limit != memory_limit or priority != IDLE_PRIORITY_CLASS):
            raise RuntimeError("Windows worker resource limits or idle priority could not be verified")
        return h
    except Exception:
        close(h); raise


def _create_process_cap_job(memory_mib=DEFAULT_PROCESS_MEMORY_MIB):
    """Job holding only this process with a per-process memory limit (no CPU rate, no priority)."""
    validate_process_memory_mib(memory_mib)
    limit = memory_mib * 1024**2
    class Basic(ctypes.Structure):
        _fields_ = [("per_process_user_time_limit", ctypes.c_int64), ("per_job_user_time_limit", ctypes.c_int64),
                    ("limit_flags", ctypes.c_uint32), ("minimum_working_set_size", ctypes.c_size_t),
                    ("maximum_working_set_size", ctypes.c_size_t), ("active_process_limit", ctypes.c_uint32),
                    ("affinity", ctypes.c_size_t), ("priority_class", ctypes.c_uint32), ("scheduling_class", ctypes.c_uint32)]
    class Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("read_operation_count", "write_operation_count", "other_operation_count", "read_transfer_count", "write_transfer_count", "other_transfer_count")]
    class Extended(ctypes.Structure):
        _fields_ = [("basic_limit_information", Basic), ("io_info", Io), ("process_memory_limit", ctypes.c_size_t), ("job_memory_limit", ctypes.c_size_t), ("peak_process_memory_used", ctypes.c_size_t), ("peak_job_memory_used", ctypes.c_size_t)]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    create = k.CreateJobObjectW; create.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]; create.restype = ctypes.c_void_p
    setinfo = k.SetInformationJobObject; setinfo.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]; setinfo.restype = ctypes.c_int
    query = k.QueryInformationJobObject; query.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]; query.restype = ctypes.c_int
    assign = k.AssignProcessToJobObject; assign.argtypes = [ctypes.c_void_p, ctypes.c_void_p]; assign.restype = ctypes.c_int
    getcur = k.GetCurrentProcess; getcur.argtypes = []; getcur.restype = ctypes.c_void_p
    close = k.CloseHandle; close.argtypes = [ctypes.c_void_p]; close.restype = ctypes.c_int
    h = create(None, None)
    if not h: raise ctypes.WinError(ctypes.get_last_error())
    try:
        ext = Extended()
        ext.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_PROCESS_MEMORY
        ext.process_memory_limit = limit
        if not setinfo(h, 9, ctypes.byref(ext), ctypes.sizeof(ext)) or not assign(h, getcur()):
            raise ctypes.WinError(ctypes.get_last_error())
        actual = Extended()
        if not query(h, 9, ctypes.byref(actual), ctypes.sizeof(actual), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if (actual.basic_limit_information.limit_flags & JOB_OBJECT_LIMIT_PROCESS_MEMORY != JOB_OBJECT_LIMIT_PROCESS_MEMORY
                or actual.process_memory_limit != limit):
            raise RuntimeError("Windows worker per-process memory limit could not be verified")
        _job_diagnostics.update(process_memory_limit=actual.process_memory_limit)
        return h
    except Exception:
        close(h); raise


_job_diagnostics = {"process_memory_limit": None, "cpu_rate": None, "cpu_flags": None, "job_limit_flags": None, "job_memory_limit": None, "priority_class": None}


def diagnostics() -> dict:
    return {"cpu_rate": _job_diagnostics["cpu_rate"],
            "cpu_flags": _job_diagnostics["cpu_flags"],
            "job_limit_flags": _job_diagnostics["job_limit_flags"],
            "job_memory_limit": _job_diagnostics["job_memory_limit"],
            "priority_class": _job_diagnostics["priority_class"],
            "process_memory_limit": _job_diagnostics["process_memory_limit"]}


def process_memory_limit_bytes() -> int | None:
    """Effective memory ceiling of this worker process: general per-process cap, else the light job limit."""
    if _process_cap_bytes is not None:
        return _process_cap_bytes
    return _job_diagnostics["job_memory_limit"] if _job is not None else None


class ComputeSlot:
    """Cross-process named mutex held for a bounded compute operation."""
    def __init__(self): self.handle = None
    def __enter__(self):
        configure_worker()
        enabled = _policy_enabled
        if sys.platform != "win32" or not (load_policy().get("enabled") if enabled is None else enabled):
            return self
        check_capacity_if_enabled()
        if load_policy().get("exclusive", True) is False:
            return self          # 非獨佔：只做記憶體餘量檢查，不佔具名互斥鎖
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
                raise admission_refusal("slot_busy", SLOT_BUSY_MESSAGE)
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
