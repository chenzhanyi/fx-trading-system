"""One-shot Windows worker for an assigned remote optimization backtest.

The SSH caller stages an immutable input bundle and a small manifest. This
module runs the regular backtest implementation and writes its result ZIP to
the per-job directory for pinned SCP download; stdout carries only metadata.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import importlib.metadata
import hashlib
import json
import os
import platform
from pathlib import Path
import sys
import zipfile


def _process_creation_time():
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    class FILETIME(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]
    creation, exit_time, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    kernel32 = ctypes.windll.kernel32
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME),
                                         ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME)]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    handle = kernel32.GetCurrentProcess()
    if not kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time),
                                    ctypes.byref(kernel), ctypes.byref(user)):
        raise OSError("cannot read worker process creation time")
    return (creation.high << 32) | creation.low
def _load_resource_controls():
    """Load only the tiny side module without pre-importing installed ``fx``."""
    path = Path(sys.executable).resolve().parent.parent / "src" / "fx" / "shadow" / "resources.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("fx_worker_resources", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def runtime_context(resources=None, workspace: Path | None = None) -> dict:
    """Stable deployed runtime and configured resource identity (no process identifiers)."""
    resources = resources or _load_resource_controls()
    if resources is None:
        raise RuntimeError("worker resource module is unavailable")
    root = resources.runtime_root()
    policy = resources.load_policy(root)
    module_path = Path(resources.__file__).resolve()
    digest = hashlib.sha256(module_path.read_bytes()).hexdigest()
    settings = resources.load_settings(root)
    # Workstation semantics default an unset data_dir to the root/cache alias.
    # Keep that same absolute path in the identity instead of making calibration
    # unavailable for legacy/default workstations.
    data_path = settings.get("data_dir", str(root / "cache"))
    if workspace is None:
        first = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else None
        workspace = first.parent.parent.parent if first and first.is_file() else first.parent.parent if first else root
    cache_path = workspace / "cache"
    versions = {}
    for package in ("numpy", "pandas", "pyarrow", "PyYAML"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    enabled = bool(policy.get("enabled"))
    cpu_percent = policy.get("cpu_percent", getattr(resources, "DEFAULT_CPU_PERCENT", 5)) if enabled else None
    memory_mib = policy.get("memory_mib", getattr(resources, "DEFAULT_MEMORY_MIB", 1024)) if enabled else None
    process_memory_mib = policy.get("process_memory_mib", getattr(resources, "DEFAULT_PROCESS_MEMORY_MIB", 2048))
    return {"python": platform.python_version(), "implementation": platform.python_implementation(),
            "platform": platform.platform(), "runtime_sha256": digest,
            "executable": str(Path(sys.executable).resolve()), "package_versions": versions,
            "data_path": data_path, "cache_path": str(cache_path.resolve()),
            "resource_policy": {"enabled": enabled,
                "cpu_percent": cpu_percent, "memory_mib": memory_mib,
                "process_memory_mib": process_memory_mib},
            "resource_applied": bool(getattr(resources, "_job", None) is not None
                                      or getattr(resources, "_process_cap_job", None) is not None)}


def require_memory() -> None:
    """Legacy 1 GiB commit reserve for runtimes without an enabled local policy."""
    if sys.platform != "win32":
        return
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    ("total_physical", ctypes.c_uint64), ("free_physical", ctypes.c_uint64),
                    ("commit_limit", ctypes.c_uint64), ("commit_available", ctypes.c_uint64),
                    ("total_virtual", ctypes.c_uint64), ("free_virtual", ctypes.c_uint64),
                    ("extended_virtual", ctypes.c_uint64)]

    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        available_mib = status.commit_available // (1024 * 1024)
        if available_mib < 1024:
            raise MemoryError(f"Windows 可提交記憶體剩餘 {available_mib} MiB，調優需要至少 1024 MiB 的餘量。")


def execute(manifest_path: Path) -> dict:
    _write_worker_marker(manifest_path)
    if manifest_path.resolve().with_name("cancel.requested").exists():
        raise RuntimeError("調優工作已取消")
    return _with_resources(_execute_compute, manifest_path)


def _resource_policy_enabled(resources) -> bool:
    if resources is not None:
        return resources.load_policy()["enabled"]
    root = Path(sys.executable).resolve().parent.parent
    path = root / "resource-policy.json"
    if path.is_file():
        policy = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(policy, dict) or type(policy.get("enabled")) is not bool:
            raise ValueError("resource-policy.json must contain an enabled boolean")
        if policy["enabled"]:
            raise RuntimeError("worker resource module is unavailable")
    if (root / "workstation.json").exists():
        raise RuntimeError("worker resource module is unavailable")
    return False


# Machine codes for "refused before compute started". ``reserve_low`` is only produced for an
# older deployed resources module whose light-profile message does not say which reserve failed.
ADMISSION_REASONS = frozenset({"slot_busy", "physical_low", "commit_low", "memory_api_failed", "reserve_low"})


class AdmissionRefused(MemoryError):
    """Raised only before ``compute`` is entered; ``str()`` keeps the worker's original message."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _admission_reason(exc: MemoryError) -> str | None:
    reason = getattr(exc, "reason", None)
    if reason in ADMISSION_REASONS:
        return reason
    # Older deployed resources modules raise plain MemoryError with these fixed texts.
    text = str(exc)
    if text == "Windows worker compute slot is busy":
        return "slot_busy"
    if text.startswith("resource policy requires at least 8 GiB free physical and 4 GiB free commit"):
        return "reserve_low"
    if text.startswith("Windows 可提交記憶體無法讀取"):
        return "memory_api_failed"
    if text.startswith("Windows 可提交記憶體剩餘"):
        return "commit_low"
    return None


def _with_resources(compute, *args) -> dict:
    resources = _load_resource_controls()
    with contextlib.ExitStack() as held:
        # Everything in this block runs before ``compute``; a MemoryError here is an
        # admission refusal, never a backtest running out of memory.
        try:
            if _resource_policy_enabled(resources):
                resources.configure_worker()
                held.enter_context(resources.ComputeSlot())
            else:
                # Share the controller probe's admission rule when the deployed module has it.
                require = getattr(resources, "require_admission", None) if resources is not None else None
                if require is None:
                    require_memory()
                else:
                    require(False)
                # General profile: per-process memory cap only (no CPU cap/slot/priority).
                # Fail-closed like the light path; an older deployed module simply lacks it.
                cap = getattr(resources, "configure_process_cap", None) if resources is not None else None
                if cap is not None:
                    cap()
        except MemoryError as exc:
            reason = _admission_reason(exc)
            if reason is None:
                raise
            raise AdmissionRefused(reason, str(exc)) from exc
        context = None
        try:
            workspace_arg = Path(args[0]).resolve() if args else None
            if workspace_arg is not None and workspace_arg.is_file():
                workspace_arg = workspace_arg.parent.parent.parent
            elif workspace_arg is not None and workspace_arg.name != "jobs":
                workspace_arg = workspace_arg.parent.parent
            context = runtime_context(resources, workspace_arg)
        except Exception:
            pass
        result = compute(*args)
        if isinstance(result, dict) and context is not None:
            result["worker_context"] = context
        return result


def _write_worker_marker(manifest_path: Path) -> None:
    # The coordinator uses this identity to stop only this worker process.
    marker = manifest_path.resolve().with_name("worker.pid.json")
    marker_tmp = marker.with_suffix(".tmp")
    marker_tmp.write_text(json.dumps({
        "pid": os.getpid(), "manifest": str(Path(manifest_path).resolve()),
        "executable": str(Path(sys.executable).resolve()),
        # Store this 64-bit value as text: Windows PowerShell 5.1 can parse
        # large JSON numbers as Double and lose the low FILETIME digits.
        "creation_filetime": str(_process_creation_time())
    }), encoding="utf-8")
    os.replace(marker_tmp, marker)


def _execute_compute(manifest_path: Path) -> dict:
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    root = Path(manifest_path).resolve().parent
    bundle = root / "input.zip"
    with zipfile.ZipFile(bundle) as zf:
        zf.extractall(root / "project")
    project = root / "project"
    os.environ["FX_DATA_DIR"] = str(project / "data")
    os.environ["FX_RUNS_DIR"] = str(project / "runs")
    os.environ["FX_STRATEGIES_DIR"] = str(project / "strategies")
    sys.path.insert(0, str(project / "src"))

    # Import from the staged project so config and dependency fingerprints
    # resolve relative to the same source tree used by the coordinator.
    from fx.cli import cmd_backtest
    from types import SimpleNamespace
    from fx.backtest.segments import _ts, overlaps_holdout, segment_range
    from fx.data.config import settings
    from fx.data.cache_files import materialize_year
    from datetime import timedelta

    req = manifest["request"]
    worker_settings = settings()
    segments = worker_settings["segments"]
    first, limit = segment_range(segments, "tune")
    start, end = _ts(req["start"]), _ts(req["end"])
    if (req.get("segment") is not None or req.get("holdout") or limit is None
            or start is None or end is None or not first <= start < end <= limit
            or overlaps_holdout(segments, start, end)):
        raise ValueError("遠端優化只允許調參段日期")
    warm_days = req.get("warmup_days", worker_settings.get("backtest", {}).get("warmup_days", 30))
    if type(warm_days) is not int or warm_days < 0:
        raise ValueError("遠端優化暖機天數不合法")
    warm = start - timedelta(days=warm_days)
    if overlaps_holdout(segments, warm, end):
        raise ValueError("遠端優化暖機觸及保留段")
    cache = root.parent.parent / "cache"
    years = set()
    for item in manifest.get("data_files", []):
        year = item["year"]
        if type(year) is not int or year in years or item.get("symbol") != req["symbol"]:
            raise ValueError("遠端優化行情清單無效")
        years.add(year)
        target = project / "data" / "m1" / req["symbol"] / f"{year}.parquet"
        materialize_year(cache, target, item["sha256"], year, warm, end)
    market_workspace = root / "market"
    market_workspace.mkdir()
    args = SimpleNamespace(strategy=req["strategy"], symbol=req["symbol"], tf=req["tf"],
                            segment=req.get("segment"), start=req.get("start"), end=req.get("end"),
                            holdout=bool(req.get("holdout", False)), tag=manifest["tag"],
                            param=list(req.get("params", {}).items()), cost=req.get("cost"),
                            spread=req.get("spread"), slippage=req.get("slippage"),
                            lots=req.get("size") if req.get("sizing") == "fixed" else None,
                            risk=req.get("size") if req.get("sizing") == "risk" else None,
                            balance=req.get("balance"), warmup_days=warm_days,
                            commission=req.get("commission_usd_per_lot", 0.0),
                            trade_through=req.get("trade_through_pips", 0.0),
                            use_spread_floor=False,
                            entrypoint="optimize",
                            disk_market=market_workspace)
    before = {p.name for p in (project / "runs").glob("*") if p.is_dir()} if (project / "runs").exists() else set()
    cmd_backtest(args)
    candidates = [p for p in (project / "runs").iterdir() if p.is_dir() and p.name not in before]
    if len(candidates) != 1 or not (candidates[0] / "params.json").is_file():
        raise RuntimeError("backtest did not create exactly one run artifact")
    run_dir = candidates[0]
    params_path = run_dir / "params.json"
    summary_path = run_dir / "summary.json"
    if not summary_path.is_file():
        raise RuntimeError("backtest result is missing summary.json")
    try:
        result_params = json.loads(params_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"backtest result params.json is invalid: {exc}") from exc
    from fx.backtest.costs import cost_mismatch
    mismatch = cost_mismatch(result_params, req)
    if mismatch is not None:
        raise RuntimeError(f"backtest result cost mismatch: {mismatch}")
    archive = root / "result.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(run_dir.rglob("*")):
            if path.is_file():
                zf.write(path, (run_dir.name + "/" + path.relative_to(run_dir).as_posix()))
    return {"run_id": run_dir.name}


def _execute_screen(manifest_path: Path, manifest_sha256: str) -> dict:
    root = manifest_path.resolve().parent
    # Publish ownership before testing the cancellation sentinel so an
    # identity-checked stop works even during startup and resource checks.
    _write_worker_marker(manifest_path)
    if (root / "cancel.requested").exists():
        raise RuntimeError("篩選工作已取消")
    return _with_resources(_execute_screen_compute, root, manifest_path, manifest_sha256)


def _execute_screen_compute(root: Path, manifest_path: Path, manifest_sha256: str) -> dict:
    body = manifest_path.read_bytes()
    if hashlib.sha256(body).hexdigest() != manifest_sha256:
        raise ValueError("screen manifest checksum mismatch")
    manifest = json.loads(body)
    bundle = root / "input.zip"
    with bundle.open("rb") as stream:
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        if digest.hexdigest() != manifest.get("bundle_sha256"):
            raise ValueError("screen input bundle checksum mismatch")
        stream.seek(0)
        with zipfile.ZipFile(stream) as zf:
            zf.extractall(root / "project")
    project = root / "project"
    os.environ["FX_STRATEGIES_DIR"] = str(project / "strategies")
    os.environ["FX_DATA_DIR"] = str(project / "data")
    os.environ["FX_RUNS_DIR"] = str(project / "runs")
    sys.path.insert(0, str(project / "src"))
    from fx.screen.remote_worker import compute
    return compute(root, manifest, manifest_sha256)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", nargs="?")
    parser.add_argument("--screen-manifest-sha256")
    parser.add_argument("--context", action="store_true")
    parser.add_argument("--workspace-root")
    args = parser.parse_args(argv)
    try:
        if args.context:
            print(json.dumps({"ok": True, "context": runtime_context(
                workspace=Path(args.workspace_root).resolve() if args.workspace_root else None)},
                separators=(",", ":")))
            return 0
        if args.manifest is None:
            raise ValueError("manifest is required")
        if args.screen_manifest_sha256 is None:
            result = execute(Path(args.manifest))
        else:
            result = _execute_screen(Path(args.manifest), args.screen_manifest_sha256)
        print(json.dumps({"ok": True, **result}, separators=(",", ":")))
    except AdmissionRefused as exc:
        print(json.dumps({"ok": False, "kind": "admission_refused", "reason": exc.reason, "error": str(exc)},
                         ensure_ascii=True))
        return 1
    except (Exception, SystemExit) as exc:
        kind = "out_of_memory" if isinstance(exc, MemoryError) else "backtest_failed"
        print(json.dumps({"ok": False, "kind": kind, "error": str(exc)}, ensure_ascii=True))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
