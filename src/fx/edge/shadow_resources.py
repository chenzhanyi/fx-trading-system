"""Small, read-only part of the existing Windows probe. No network or market prices."""
from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shutil

MIB = 1024**2
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")
SHA = re.compile(r"[a-f0-9]{64}")


def _read(path):
    try:
        obj = json.loads(path.read_bytes())
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def cpu_ticks():
    """Busy and total 100 ns ticks across all processors. CPU usage is a difference between probes."""
    try:
        fn = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemTimes
        parts = [ctypes.c_ulonglong() for _ in range(3)]
        if fn(*(ctypes.byref(p) for p in parts)):
            idle, kernel, user = [p.value for p in parts]
            return [kernel + user - idle, kernel + user]
    except (OSError, AttributeError):
        pass
    return None


def working_set_mib():
    try:
        from ctypes import wintypes
        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
                (key, ctypes.c_size_t) for key in ("peak_rss", "rss", "a", "b", "c", "d", "e", "f")]
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        fn = ctypes.WinDLL("psapi").GetProcessMemoryInfo
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        v = Counters()
        v.cb = ctypes.sizeof(v)
        if fn(k32.GetCurrentProcess(), ctypes.byref(v), v.cb):
            return v.rss / MIB
    except (OSError, AttributeError):
        pass
    return None


def volume_usage(paths):
    volumes = {}
    for role, path in paths.items():
        while not path.exists() and path != path.parent:
            path = path.parent
        dev = str(path.stat().st_dev)
        if dev not in volumes:
            v = shutil.disk_usage(path)
            volumes[dev] = {"id": dev, "roles": [], "total_mib": v.total // MIB, "free_mib": v.free // MIB}
        volumes[dev]["roles"].append(role)
    return list(volumes.values())


def observation():
    """Send selected fields only. In particular do not export accounts, commands or host paths."""
    from ..master.policy import apply_live_collection, load_policy
    from .settings import EdgeConfig, merged_settings
    try:
        from ..data.config import ROOT
        cfg = EdgeConfig.from_settings(merged_settings(root=ROOT), ROOT)
        st = _read(cfg.status_file)
        quotes = []
        for source in st.get("sources", []):
            for sym in source.get("symbols", []):
                quotes.append({"source": source["source"], "symbol": sym["symbol"], "bar": sym.get("last_bar"),
                               "gaps": sym.get("gaps_open"), "kind": "source", "at": st.get("now")})
        try:
            policy = load_policy()
            if not os.environ.get("FX_MASTER_POLICY"):
                policy = apply_live_collection(policy, state_file=cfg.bridge_state)
        except (FileNotFoundError, ValueError):
            policy = {"serve": {}}
        for symbol, served in policy["serve"].items():
            if served:
                status = _read(cfg.master_dir / symbol / "status.json")
                quotes.append({"source": policy["serve_as_source"], "symbol": symbol, "kind": "master",
                               "bar": status.get("last_complete_bar"), "at": status.get("checked_at"),
                               "gap_at": status.get("last_market_outage"),
                               "policy": status.get("policy_sha256"),
                               "gaps": 0 if status.get("behind") is False else None})
        shadow = st.get("shadow") or {}
        lane = shadow.get("lane") or {}
        pub = shadow.get("publisher") or {}
        pipelines = []
        for name, info in (lane.get("pipelines") or {}).items():
            if not ID.fullmatch(name):
                continue
            costs = info.get("placement_cost") or {}
            ledger = cfg.shadow_dir / name / "ledger.sqlite3"
            pipelines.append({**costs, "id": name, "state": info.get("state"),
                              "ledger_mib": math.ceil(ledger.stat().st_size / MIB) if ledger.is_file() else None})
        return public_observation({"edge_at": st.get("now"), "engine": st.get("code_sha"),
            "autonomous": cfg.shadow_enabled and bool(lane.get("now")), "lane_at": lane.get("now"),
            "maintenance": cfg.hold_file.exists() or cfg.stop_file.exists(),
            "publisher_ok": bool(pub.get("last_run_at")) and not pub.get("error")
                and all(not p.get("error") for p in (pub.get("pipelines") or {}).values()),
            "chain_ok": shadow.get("outbox_chain_ok"), "disk_ok": st.get("disk_free_mib", 0) > cfg.disk_warn_mib,
            "ticks": cpu_ticks(), "quotes": quotes, "pipelines": pipelines,
            "volumes": volume_usage({"ledger": cfg.shadow_dir, "master": cfg.master_dir,
                                     "live": cfg.live_dir, "outbox": cfg.outbox_dir})})
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def public_observation(obj):
    if not isinstance(obj, dict):
        return None
    def table(key, fields):
        rows = obj.get(key)
        if not isinstance(rows, list) or len(rows) > 256:
            return []
        return [{k: safe(k, row[k]) for k in fields if k in row} for row in rows if isinstance(row, dict)]

    def safe(key, value):
        if key == "roles":
            return [r for r in ("ledger", "master", "live", "outbox") if isinstance(value, list) and r in value]
        if key in {"code_sha256", "sheet_sha256", "deps_sha256", "policy", "external_sha256"}:
            return value if isinstance(value, str) and SHA.fullmatch(value) else None
        if key in {"bar", "at", "gap_at", "lane_at", "edge_at"}:
            from .outbox import parse_iso
            try:
                if isinstance(value, str) and len(value) <= 40:
                    parse_iso(value)
                    return value
            except ValueError:
                pass
            return None
        if type(value) in (int, float):
            return value if math.isfinite(value) and 0 <= value <= 2**63 else None
        return value if isinstance(value, str) and ID.fullmatch(value) else None

    result = {key: safe(key, obj.get(key)) for key in ("edge_at", "lane_at", "engine")}
    result.update({key: obj.get(key) if type(obj.get(key)) is bool else None
                   for key in ("autonomous", "maintenance", "publisher_ok", "chain_ok", "disk_ok")})
    ticks = obj.get("ticks")
    result["ticks"] = ticks if (isinstance(ticks, list) and len(ticks) == 2 and
                                 all(type(t) is int for t in ticks) and 0 <= ticks[0] <= ticks[1] < 2**64) else None
    result["quotes"] = table("quotes", ("source", "symbol", "kind", "bar", "at", "gaps", "gap_at", "policy"))
    result["volumes"] = table("volumes", ("id", "roles", "total_mib", "free_mib"))
    result["pipelines"] = table("pipelines", ("id", "state", "symbol", "timeframe", "warmup_days", "cpu_pct",
                                  "memory_mib", "ledger_mib", "external_sha256", "code_sha256", "sheet_sha256",
                                  "deps_sha256", "version"))
    return result
