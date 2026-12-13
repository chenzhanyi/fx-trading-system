"""進程內診斷（只讀）：逐執行緒 CPU 時間 + Python 呼叫堆疊取樣。

用途：常駐服務空轉耗 CPU 時，外部工具（sample/ps）看不到 Python 層的函式，
又不能對運行中的進程注入代碼（macOS 需要 root）。這裡在進程內：

- 每個執行緒的 user+system CPU 秒數：macOS 用 Mach ``task_threads``/``thread_info``
  （只查本進程，不需特權）；其他平台沒有就只給堆疊。
- 堆疊取樣：``sys._current_frames()``，每 ``interval`` 秒取一次，按執行緒彙總最常見的堆疊。

不改任何狀態；取樣期間佔用呼叫它的那條請求執行緒。
"""
from __future__ import annotations

import collections
import ctypes
import ctypes.util
import sys
import threading
import time
import traceback

MAX_SECONDS = 120
_IDLE_LEAVES = {"wait", "_wait_for_tstate_lock", "select", "poll", "accept", "serve_forever",
                "readinto", "recv_into", "_read_status", "readline", "sleep", "get", "_communicate",
                "_try_wait", "communicate", "join"}


def _mach_thread_cpu() -> dict[int, float] | None:
    """native thread id → 累計 CPU 秒（user+system）；非 macOS 或失敗回 None。"""
    if sys.platform != "darwin":
        return None
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"))
        task = ctypes.c_uint.in_dll(libc, "mach_task_self_").value
        threads = ctypes.POINTER(ctypes.c_uint)()
        count = ctypes.c_uint()
        if libc.task_threads(task, ctypes.byref(threads), ctypes.byref(count)) != 0:
            return None
        out = {}
        try:
            for i in range(count.value):
                port = threads[i]
                ident = (ctypes.c_uint64 * 3)()
                n = ctypes.c_uint(6)
                basic = (ctypes.c_int * 10)()
                m = ctypes.c_uint(10)
                if (libc.thread_info(port, 4, ident, ctypes.byref(n)) == 0 and      # THREAD_IDENTIFIER_INFO
                        libc.thread_info(port, 3, basic, ctypes.byref(m)) == 0):    # THREAD_BASIC_INFO
                    out[int(ident[0])] = basic[0] + basic[1] / 1e6 + basic[2] + basic[3] / 1e6
                libc.mach_port_deallocate(task, port)
        finally:
            libc.vm_deallocate(task, ctypes.cast(threads, ctypes.c_void_p),
                               ctypes.c_size_t(count.value * ctypes.sizeof(ctypes.c_uint)))
        return out
    except (OSError, AttributeError, ValueError):
        return None


def _names() -> dict[int, tuple[str, int | None]]:
    return {t.ident: (t.name, getattr(t, "native_id", None)) for t in threading.enumerate()}


def _frame_key(frame, depth: int) -> tuple[str, bool]:
    stack = traceback.extract_stack(frame)[-depth:]
    if not stack:
        return "", False
    idle = stack[-1].name in _IDLE_LEAVES
    text = " ← ".join(f"{f.filename.rsplit('src/', 1)[-1]}:{f.lineno} {f.name}" for f in reversed(stack))
    return text, idle


def sample(seconds: float = 20.0, interval: float = 0.02, depth: int = 10, top: int = 5) -> dict:
    seconds = max(1.0, min(float(seconds), MAX_SECONDS))
    interval = max(0.005, min(float(interval), 1.0))
    me = threading.get_ident()
    cpu0, t0 = _mach_thread_cpu(), time.monotonic()
    stacks: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    seen, active = collections.Counter(), collections.Counter()
    native: dict[str, int | None] = {}
    rounds = 0
    while time.monotonic() - t0 < seconds:
        names = _names()
        for ident, frame in sys._current_frames().items():
            if ident == me:
                continue
            name, nid = names.get(ident, (f"thread-{ident}", None))
            native[name] = nid
            key, idle = _frame_key(frame, depth)
            seen[name] += 1
            if not idle:
                active[name] += 1
                stacks[name][key] += 1
        rounds += 1
        time.sleep(interval)
    elapsed = time.monotonic() - t0
    cpu1 = _mach_thread_cpu()
    cpu_by_native = ({k: v - cpu0.get(k, 0.0) for k, v in cpu1.items()}
                     if cpu0 is not None and cpu1 is not None else None)
    rows = []
    for name in seen:
        nid = native.get(name)
        cpu = cpu_by_native.get(nid) if cpu_by_native is not None and nid is not None else None
        rows.append({"thread": name, "cpu_s": None if cpu is None else round(cpu, 3),
                     "active_share": round(active[name] / seen[name], 3),
                     "top_stacks": [{"n": n, "stack": k} for k, n in stacks[name].most_common(top)]})
    rows.sort(key=lambda r: (-(r["cpu_s"] or 0), -r["active_share"]))
    total = None
    if cpu_by_native is not None:
        total = round(sum(v for v in cpu_by_native.values() if v > 0), 3)
    return {"seconds": round(elapsed, 2), "rounds": rounds, "process_cpu_s": total, "threads": rows}
