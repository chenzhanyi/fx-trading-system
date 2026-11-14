"""One-shot Windows worker for an assigned remote optimization backtest.

The SSH caller stages an immutable input bundle and a small manifest. This
module runs the regular backtest implementation and writes its result ZIP to
the per-job directory for pinned SCP download; stdout carries only metadata.
"""
from __future__ import annotations

import argparse
import importlib.util
import hashlib
import json
import os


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
from pathlib import Path
import shutil
import sys
import os
import zipfile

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


def _resource_policy_enabled() -> bool:
    path = Path(sys.executable).resolve().parent.parent / "resource-policy.json"
    if not path.exists():
        return False
    policy = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(policy, dict) or not isinstance(policy.get("enabled"), bool):
        raise ValueError("resource-policy.json must contain an enabled boolean")
    return policy["enabled"]


def execute(manifest_path: Path) -> dict:
    enabled = _resource_policy_enabled()
    if enabled:
        resources = _load_resource_controls()
        if resources is None:
            raise RuntimeError("resource policy is enabled but worker resource module is unavailable")
        resources.configure_worker()
        with resources.ComputeSlot():
            return _execute_compute(manifest_path)
    require_memory()
    return _execute_compute(manifest_path)


def _execute_compute(manifest_path: Path) -> dict:
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    # Manifest and bundle live in a unique per-job directory. The path comes
    # from the invoking process, so it does not need environment expansion.
    root = Path(manifest_path).resolve().parent
    # The coordinator uses this identity to stop only this worker process.
    marker = root / "worker.pid.json"
    marker_tmp = marker.with_suffix(".tmp")
    marker_tmp.write_text(json.dumps({
        "pid": os.getpid(), "manifest": str(Path(manifest_path).resolve()),
        "executable": str(Path(sys.executable).resolve()),
        # Store this 64-bit value as text: Windows PowerShell 5.1 can parse
        # large JSON numbers as Double and lose the low FILETIME digits.
        "creation_filetime": str(_process_creation_time())
    }), encoding="utf-8")
    os.replace(marker_tmp, marker)
    bundle = root / "input.zip"
    with zipfile.ZipFile(bundle) as zf:
        zf.extractall(root / "project")
    project = root / "project"
    for item in manifest.get("data_files", []):
        source = Path.home() / manifest["cache_root"] / item["name"]
        digest = hashlib.sha256()
        with source.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != item["sha256"]:
            raise ValueError("cached market file checksum mismatch")
        target = project / "data" / "m1" / item["symbol"] / f"{item['year']}.parquet"
        target.parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as src, target.open("wb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
    os.environ["FX_DATA_DIR"] = str(project / "data")
    os.environ["FX_RUNS_DIR"] = str(project / "runs")
    os.environ["FX_STRATEGIES_DIR"] = str(project / "strategies")
    sys.path.insert(0, str(project / "src"))

    # Import from the staged project so config and dependency fingerprints
    # resolve relative to the same source tree used by the coordinator.
    from fx.cli import cmd_backtest
    from types import SimpleNamespace
    req = manifest["request"]
    market_workspace = root / "market"
    market_workspace.mkdir()
    args = SimpleNamespace(strategy=req["strategy"], symbol=req["symbol"], tf=req["tf"],
                            segment=req.get("segment"), start=req.get("start"), end=req.get("end"),
                            holdout=bool(req.get("holdout", False)), tag=manifest["tag"],
                            param=list(req.get("params", {}).items()), cost=req.get("cost"),
                            spread=req.get("spread"), slippage=req.get("slippage"),
                            lots=req.get("size") if req.get("sizing") == "fixed" else None,
                            risk=req.get("size") if req.get("sizing") == "risk" else None,
                            balance=req.get("balance"), warmup_days=req.get("warmup_days"),
                            disk_market=market_workspace)
    before = {p.name for p in (project / "runs").glob("*") if p.is_dir()} if (project / "runs").exists() else set()
    cmd_backtest(args)
    candidates = [p for p in (project / "runs").iterdir() if p.is_dir() and p.name not in before]
    if len(candidates) != 1 or not (candidates[0] / "params.json").is_file():
        raise RuntimeError("backtest did not create exactly one run artifact")
    run_dir = candidates[0]
    archive = root / "result.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(run_dir.rglob("*")):
            if path.is_file():
                zf.write(path, (run_dir.name + "/" + path.relative_to(run_dir).as_posix()))
    return {"run_id": run_dir.name}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest")
    args = parser.parse_args(argv)
    try:
        result = execute(Path(args.manifest))
        print(json.dumps({"ok": True, **result}, separators=(",", ":")))
    except (Exception, SystemExit) as exc:
        kind = "out_of_memory" if isinstance(exc, MemoryError) else "backtest_failed"
        print(json.dumps({"ok": False, "kind": kind, "error": str(exc)}, ensure_ascii=True))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
