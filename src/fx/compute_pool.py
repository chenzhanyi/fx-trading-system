"""Mac-side compute ledger ("算力池") for every execution station (Mac ``local`` + Windows workers).

One model decides where work may run:

* Each station has a memory budget in MiB = total memory − reserve. Total memory comes from the
  worker probe (``total_physical_bytes``) when it reports one, else from ``compute_pool.hosts.<id>
  .memory_mib``, else ``compute_pool.default_memory_mib``. The Mac reads its own total memory
  (``compute_pool.hosts.local.memory_mib`` overrides it).
* Live headroom: when a station reports its free physical memory (Windows probe
  ``admission.physical_available_bytes``; the Mac reads ``vm_stat`` free + inactive + speculative
  pages only when ``hosts.local.live_check`` is true — off by default), NEW work must also fit in ``free − free_floor_mib``. Work already running is inside that
  free figure, so only new placements count against it; within one planning pass each newly
  planned item is subtracted as it is planned. Without the metric only the static budget applies.
* A "light" station (probe ``resource_profile == "light"`` or ``compute_pool.hosts.<id>.light``) is
  exactly ONE exclusive slot for any work, matching the worker-side compute mutex: one shadow
  pipeline holds it for its whole session, so a burst job cannot start there and vice versa.
* Shadow pipelines are long-lived and real-time, so they are reserved first: shadow placement
  ignores burst jobs on normal stations (bursts are short and the next one sees less leftover).
  Burst jobs (screening, optimisation) only use what shadow pipelines leave and never preempt them;
  when nothing fits they stay queued. At most one burst job per station, as before.

Shadow load is derived on every call from the journal list and ``_assignments.json``; a pipeline
assigned to a disabled, removed or down station is counted on the Mac, because that is where the
runner executes it. Burst reservations live in memory (``acquire``/``release``/``owners``, the
former ``WorkerSlots`` surface).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from threading import Lock

LOCAL = "local"
MIB = 1024 ** 2
# Probe states in which the runner cannot reach the worker and processes the pipeline on the Mac.
DOWN_STATES = frozenset({"offline", "disabled", "ssh_online", "incompatible"})
BURST_KINDS = ("screen", "optimize")
DEFAULTS = {
    "reserve_mib": 4096,
    "free_floor_mib": 1536,
    "default_memory_mib": 8192,
    "cost_mib": {"shadow_pipeline": 400, "screen_process": 1024, "optimize_job": 1024},
    "hosts": {},
}


# ── settings ───────────────────────────────────────────────────────────────────
def _mib(value, name, low=0):
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        raise ValueError(f"compute_pool.{name} 須為不小於 {low} 的整數（MiB）")
    return value


def pool_settings(cfg: dict) -> dict:
    """Validated ``compute_pool`` section with defaults, plus ``screen_workers`` from ``screen.workers``."""
    raw = (cfg or {}).get("compute_pool") or {}
    if not isinstance(raw, dict):
        raise ValueError("compute_pool 須為映射")
    costs = dict(DEFAULTS["cost_mib"])
    given = raw.get("cost_mib") or {}
    if not isinstance(given, dict):
        raise ValueError("compute_pool.cost_mib 須為映射")
    for key, value in given.items():
        if key not in costs:
            raise ValueError(f"compute_pool.cost_mib 不認識 {key}")
        costs[key] = _mib(value, f"cost_mib.{key}", 1)
    hosts = {}
    for wid, entry in (raw.get("hosts") or {}).items():
        if not isinstance(wid, str) or not isinstance(entry, dict):
            raise ValueError("compute_pool.hosts 須為工作站代號 → 設定映射")
        item = {}
        for key in ("memory_mib", "reserve_mib", "free_floor_mib"):
            if key in entry:
                item[key] = _mib(entry[key], f"hosts.{wid}.{key}", 1 if key == "memory_mib" else 0)
        for key in ("light", "live_check"):
            if key in entry:
                if not isinstance(entry[key], bool):
                    raise ValueError(f"compute_pool.hosts.{wid}.{key} 須為布林值")
                item[key] = entry[key]
        unknown = set(entry) - {"memory_mib", "reserve_mib", "free_floor_mib", "light", "live_check"}
        if unknown:
            raise ValueError(f"compute_pool.hosts.{wid} 不認識 {', '.join(sorted(unknown))}")
        hosts[wid] = item
    workers = ((cfg or {}).get("screen") or {}).get("workers", 6)
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        workers = 1
    return {"reserve_mib": _mib(raw.get("reserve_mib", DEFAULTS["reserve_mib"]), "reserve_mib"),
            "free_floor_mib": _mib(raw.get("free_floor_mib", DEFAULTS["free_floor_mib"]), "free_floor_mib"),
            "default_memory_mib": _mib(raw.get("default_memory_mib", DEFAULTS["default_memory_mib"]),
                                       "default_memory_mib", 1),
            "cost_mib": costs, "hosts": hosts, "screen_workers": workers}


def local_memory_mib() -> int | None:
    """Total physical memory of this machine in MiB, or None when it cannot be read."""
    try:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        if total > 0:
            return total // MIB
    except (ValueError, OSError, AttributeError):
        pass
    try:
        out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2, check=False)
        value = int(out.stdout.strip())
        return value // MIB if value > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


_local_free_cache: tuple[float, int | None] | None = None


def _vm_stat_available_mib() -> int | None:
    out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=2, check=False).stdout
    lines = out.splitlines()
    m = re.search(r"page size of (\d+) bytes", lines[0]) if lines else None
    if m is None:
        return None
    pages = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        value = value.strip().rstrip(".")
        if value.isdigit():
            pages[name.strip()] = int(value)
    if not {"Pages free", "Pages inactive"} <= set(pages):
        return None
    total = pages["Pages free"] + pages["Pages inactive"] + pages.get("Pages speculative", 0)
    return total * int(m.group(1)) // MIB


def local_available_mib() -> int | None:
    """Memory this Mac can hand out now (free + inactive + speculative pages), cached 5 seconds;
    None when it cannot be read (then only the static budget applies)."""
    global _local_free_cache
    now = time.monotonic()
    if _local_free_cache is not None and now - _local_free_cache[0] < 5:
        return _local_free_cache[1]
    try:
        value = _vm_stat_available_mib()
    except (OSError, ValueError, subprocess.SubprocessError):
        value = None
    _local_free_cache = (now, value)
    return value


def probe_available_mib(row: dict | None) -> int | None:
    """Free physical memory reported by a workstation probe, in MiB."""
    admission = row.get("admission") if isinstance(row, dict) else None
    value = admission.get("physical_available_bytes") if isinstance(admission, dict) else None
    return value // MIB if type(value) is int and value >= 0 else None


def probe_total_bytes(row: dict | None) -> int | None:
    """``total_physical_bytes`` from a probe row (top level or inside ``admission``), when valid."""
    if not isinstance(row, dict):
        return None
    for value in (row.get("total_physical_bytes"), (row.get("admission") or {}).get("total_physical_bytes")
                  if isinstance(row.get("admission"), dict) else None):
        if type(value) is int and value > 0:
            return value
    return None


def burst_cost(kind: str, wid: str, ps: dict) -> int:
    """Memory a burst job reserves: local screening runs ``screen.workers`` processes, a remote one
    dispatches its backtests one at a time."""
    costs = ps["cost_mib"]
    if kind == "screen":
        return costs["screen_process"] * (ps["screen_workers"] if wid == LOCAL else 1)
    return costs["optimize_job"]


# ── stations and load ──────────────────────────────────────────────────────────
_READ = object()


def station(wid: str, row: dict | None, ps: dict, *, local_total: int | None = None, local_free=_READ) -> dict:
    """Static budget plus live free memory (``live_free_mib``, None when not reported).

    ``local_free``: the Mac's free memory in MiB (None = unknown); read live when omitted."""
    entry = ps["hosts"].get(wid, {})
    reserve = entry.get("reserve_mib", ps["reserve_mib"])
    probed = probe_total_bytes(row)
    if wid == LOCAL and "memory_mib" not in entry and local_total is None:
        local_total = local_memory_mib()
    if wid == LOCAL and "memory_mib" not in entry and local_total:
        total, source = local_total, "local"
    elif probed is not None:
        total, source = probed // MIB, "probe"
    elif "memory_mib" in entry:
        total, source = entry["memory_mib"], "config"
    else:
        total, source = ps["default_memory_mib"], "default"
    light = bool(entry.get("light")) or (isinstance(row, dict) and row.get("resource_profile") == "light")
    if wid == LOCAL:
        # The Mac's "free" figure (vm_stat) understates reclaimable memory (file cache, compressor) and the
        # Mac swaps rather than failing, so its live check is opt-in (hosts.local.live_check: true).
        if not entry.get("live_check", False):
            live = None
        else:
            live = local_available_mib() if local_free is _READ else local_free
    else:
        live = probe_available_mib(row)
    return {"id": wid, "total_mib": total, "reserve_mib": reserve, "budget_mib": max(0, total - reserve),
            "memory_source": source, "light": light, "live_free_mib": live,
            "free_floor_mib": entry.get("free_floor_mib", ps["free_floor_mib"])}


def live_fits(st: dict, cost: int, new_mib: int = 0) -> bool:
    """New work of ``cost`` MiB fits in the live free memory, after ``new_mib`` already planned in this
    pass (work already running is inside the reported free figure). True without the metric."""
    live = st.get("live_free_mib")
    return live is None or new_mib + cost <= live - st.get("free_floor_mib", 0)


def usable(row: dict | None) -> bool:
    """A Windows station may receive new work (same criteria as automatic enrolment)."""
    row = row or {}
    return (row.get("state") == "ready" and (row.get("client") or {}).get("accepting") is not False
            and (row.get("admission") or {}).get("ok") is not False)


def effective_station(pipeline: str, assignments: dict, hosts: dict, rows_by_id: dict) -> str:
    """Where the runner actually executes a pipeline: its assigned station unless that station is
    removed, disabled or down (then the Mac)."""
    wid = assignments.get(pipeline)
    host = hosts.get(wid) if wid else None
    if host is None or not getattr(host, "enabled", False):
        return LOCAL
    row = rows_by_id.get(wid)
    if isinstance(row, dict) and row.get("state") in DOWN_STATES:
        return LOCAL
    return wid


def shadow_load(ids, assignments: dict, hosts: dict, rows) -> dict[str, list[str]]:
    rows_by_id = {r.get("id"): r for r in rows or [] if isinstance(r, dict)}
    load: dict[str, list[str]] = {}
    for pid in ids:
        load.setdefault(effective_station(pid, assignments, hosts, rows_by_id), []).append(pid)
    return load


def fits_shadow(st: dict, count: int, ps: dict, *, burst: bool = False, cap: int | None = None,
                new_mib: int = 0) -> bool:
    """Whether one more (new) shadow pipeline fits next to ``count`` existing ones; ``new_mib`` is what
    this pass already planned onto the station and is not yet inside its live free memory."""
    if cap is not None and count >= cap:
        return False
    cost = ps["cost_mib"]["shadow_pipeline"]
    if st["light"]:
        return count == 0 and not burst and live_fits(st, cost, new_mib)
    return (count + 1) * cost <= st["budget_mib"] and live_fits(st, cost, new_mib)


def within_budget(st: dict, count: int, ps: dict, *, cap: int | None = None) -> bool:
    """Whether ``count`` shadow pipelines may stay on this station."""
    if cap is not None and count > cap:
        return False
    if st["light"]:
        return count <= 1
    return count * ps["cost_mib"]["shadow_pipeline"] <= st["budget_mib"]


def fits_burst(st: dict, shadow_count: int, cost: int, ps: dict, *, busy: bool) -> bool:
    if busy or not live_fits(st, cost):
        return False
    if st["light"]:
        return shadow_count == 0
    return shadow_count * ps["cost_mib"]["shadow_pipeline"] + cost <= st["budget_mib"]


def _usage(st: dict, count: int, ps: dict, burst: tuple[str, int] | None) -> dict:
    shadow_mib = count * ps["cost_mib"]["shadow_pipeline"]
    burst_mib = burst[1] if burst else 0
    return {**st, "shadow": count, "shadow_mib": shadow_mib, "burst": burst[0] if burst else None,
            "burst_mib": burst_mib, "used_mib": shadow_mib + burst_mib}


def _frac(st: dict, count: int, ps: dict) -> float:
    if st["light"]:
        return float(count)
    if st["budget_mib"] <= 0:
        return float("inf")
    return count * ps["cost_mib"]["shadow_pipeline"] / st["budget_mib"]


def choose_shadow_station(rows, hosts: dict, load: dict, ps: dict, *, caps: dict | None = None,
                          bursts: dict | None = None, local_total: int | None = None, local_free=_READ,
                          pending: dict | None = None) -> tuple[str | None, str]:
    """Pick a station for one new shadow pipeline: a usable Windows station where it fits (fewest
    pipelines first, then lowest memory share), else the Mac when it fits, else None and a reason.
    ``pending``: MiB already placed per station earlier in the same pass (not yet in live free memory)."""
    caps, bursts, pending = caps or {}, bursts or {}, pending or {}
    options = []
    for row in rows or []:
        wid = row.get("id")
        host = hosts.get(wid)
        if host is None or not getattr(host, "enabled", False) or not usable(row):
            continue
        st = station(wid, row, ps)
        count = len(load.get(wid, ()))
        if fits_shadow(st, count, ps, burst=wid in bursts, cap=caps.get(wid), new_mib=pending.get(wid, 0)):
            options.append((count, _frac(st, count + 1, ps), wid))
    if options:
        return min(options)[2], ""
    st = station(LOCAL, None, ps, local_total=local_total, local_free=local_free)
    if fits_shadow(st, len(load.get(LOCAL, ())), ps, cap=caps.get(LOCAL), new_mib=pending.get(LOCAL, 0)):
        return LOCAL, ""
    return None, "Windows 工作站不可用或已滿（記憶體預算或上限），Mac 也已無餘量"


# ── rebalance planner ──────────────────────────────────────────────────────────
def plan_rebalance(ids, assignments: dict, hosts: dict, rows, ps: dict, *, caps: dict | None = None,
                   bursts: dict | None = None, local_total: int | None = None, local_free=_READ) -> dict:
    """Plan pipeline moves. Sticky and greedy: a pipeline only moves when its station is removed,
    disabled or down, the station is over budget, or spreading pipelines over usable stations
    reduces a gap of two or more. Never moves onto an unusable station, never onto the Mac for
    balance (only to rescue a pipeline). Deterministic for the same inputs."""
    caps, bursts = caps or {}, dict(bursts or {})
    rows_by_id = {r.get("id"): r for r in rows or [] if isinstance(r, dict)}
    station_ids = [LOCAL] + sorted(w for w, h in hosts.items() if getattr(h, "enabled", False))
    stations = {w: station(w, rows_by_id.get(w), ps, local_total=local_total, local_free=local_free)
                for w in station_ids}
    receivable = [LOCAL] + [w for w in station_ids[1:] if usable(rows_by_id.get(w))]
    origin = {pid: assignments.get(pid) or LOCAL for pid in sorted(ids)}
    place: dict[str, str] = {}
    why: dict[str, str] = {}
    evacuate: list[str] = []
    for pid, want in origin.items():
        if want != LOCAL:
            host, row = hosts.get(want), rows_by_id.get(want)
            reason = ("工作站已不在設定中" if host is None else "工作站已停用" if not getattr(host, "enabled", False)
                      else "工作站離線或未就緒" if isinstance(row, dict) and row.get("state") in DOWN_STATES else None)
            if reason:
                why[pid] = reason
                evacuate.append(pid)
                continue
        place[pid] = want
    count = {w: 0 for w in station_ids}
    for pid, w in place.items():
        count[w] = count.get(w, 0) + 1
    for w in station_ids:
        members = sorted(p for p, s in place.items() if s == w)
        while members and not within_budget(stations[w], len(members), ps, cap=caps.get(w)):
            pid = members.pop()
            del place[pid]
            count[w] -= 1
            why[pid] = ("低用量工作站同時只能運行一項" if stations[w]["light"] else "工作站記憶體預算不足")
            evacuate.append(pid)

    # Live free memory already contains every pipeline running on a station; a pipeline planned onto a
    # station it is not running on is new there and is charged against that station's live headroom.
    cost = ps["cost_mib"]["shadow_pipeline"]
    running = {pid: effective_station(pid, assignments, hosts, rows_by_id) for pid in origin}
    new_mib = {w: 0 for w in station_ids}
    charged: dict[str, str] = {}

    def fits(w, pid):
        st = stations[w]
        static = fits_shadow({**st, "live_free_mib": None}, count[w], ps, burst=w in bursts, cap=caps.get(w))
        return static and (running[pid] == w or live_fits(st, cost, new_mib.get(w, 0)))

    def put(pid, w):
        old = charged.pop(pid, None)
        if old is not None:
            new_mib[old] -= cost
        if running[pid] != w:
            new_mib[w] = new_mib.get(w, 0) + cost
            charged[pid] = w

    unplaced = []
    for pid in sorted(evacuate):
        options = [(w == LOCAL, count[w], _frac(stations[w], count[w] + 1, ps), w)
                   for w in receivable if w != origin[pid] and fits(w, pid)]
        if not options:
            unplaced.append({"pipeline": pid, "station": origin[pid], "reason": why[pid] + "，沒有可容納的工作站"})
            place[pid] = origin[pid]
            count[origin[pid]] = count.get(origin[pid], 0) + 1
            continue
        target = min(options)[3]
        place[pid] = target
        put(pid, target)
        count[target] += 1
    # Spread: move one pipeline at a time from the fullest usable station to the emptiest usable
    # Windows station while their counts differ by two or more. Each move lowers the sum of squared
    # counts, so this terminates.
    balance = {}
    for _ in range(len(origin) * max(1, len(station_ids)) + 1):
        best = None
        for src in sorted(receivable, key=lambda w: (-count[w], w)):
            members = sorted(p for p, s in place.items() if s == src)
            if not members:
                continue
            # Prefer a pipeline that already moves (no extra move), then the last by id.
            moved = [p for p in members if origin[p] != src]
            pid = moved[-1] if moved else members[-1]
            for dst in sorted((w for w in receivable if w != LOCAL and w != src),
                              key=lambda w: (count[w], _frac(stations[w], count[w] + 1, ps), w)):
                if count[src] - count[dst] >= 2 and fits(dst, pid):
                    best = (src, dst, pid)
                    break
            if best:
                break
        if best is None:
            break
        src, dst, pid = best
        if pid not in why:
            balance[pid] = (src, count[src], dst, count[dst])
        place[pid] = dst
        put(pid, dst)
        count[src] -= 1
        count[dst] += 1
    moves = []
    for pid in sorted(origin):
        if place[pid] == origin[pid]:
            continue
        if pid in why:
            reason = why[pid]
        else:
            src, n_src, dst, n_dst = balance[pid]
            reason = f"分散負載（原有 {n_src} 條，目標 {n_dst} 條）"
        moves.append({"pipeline": pid, "from": origin[pid], "to": place[pid], "reason": reason})
    before = {w: 0 for w in station_ids}
    for w in origin.values():
        before[w] = before.get(w, 0) + 1
    out_stations = []
    for w in sorted(set(station_ids) | set(count), key=lambda w: (w != LOCAL, w)):
        st = stations.get(w) or station(w, rows_by_id.get(w), ps)
        out_stations.append({**_usage(st, count.get(w, 0), ps, bursts.get(w)), "before": before.get(w, 0),
                             "usable": w in receivable})
    digest = hashlib.sha256(json.dumps({"moves": moves, "assignments": {p: origin[p] for p in sorted(origin)}},
                                       sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    return {"plan_id": digest, "moves": moves, "unplaced": unplaced, "stations": out_stations}


# ── the ledger ─────────────────────────────────────────────────────────────────
class ComputePool:
    """Thread-safe ledger shared by shadow placement and the screening / optimisation schedulers.

    ``settings``  -> the application settings dict (default: ``fx.data.config.settings``)
    ``inventory`` -> cached workstation probe rows (must not block on SSH)
    ``shadow``    -> ``(pipeline ids, assignments, hosts)`` for the current shadow pipelines
    Without ``shadow`` the pool behaves like the old one-burst-per-station slots.
    """

    def __init__(self, *, settings=None, inventory=None, shadow=None, local_total=None, local_free=None):
        self._settings_fn = settings
        self._local_free = local_free
        self._inventory = inventory or (lambda: [])
        self._shadow = shadow
        self._local_total = local_total
        self._lock = Lock()
        self._owners: dict[str, tuple[str, int]] = {}
        self.config_error = None

    # inputs
    def settings(self) -> dict:
        if self._settings_fn is None:
            from .data.config import settings as load
            cfg = load()
        else:
            cfg = self._settings_fn()
        try:
            ps = pool_settings(cfg)
            self.config_error = None
        except ValueError as exc:
            self.config_error = str(exc)
            ps = pool_settings({"screen": (cfg or {}).get("screen") or {}})
        return ps

    def local_total(self) -> int | None:
        if self._local_total is None:
            self._local_total = local_memory_mib() or 0
        return self._local_total or None

    def local_free(self) -> int | None:
        """The Mac's live free memory in MiB (None = unknown)."""
        return self._local_free() if self._local_free is not None else local_available_mib()

    def _station(self, wid, row, ps):
        if wid == LOCAL:
            return station(wid, row, ps, local_total=self.local_total(), local_free=self.local_free())
        return station(wid, row, ps)

    def _rows(self):
        try:
            return [r for r in (self._inventory() or []) if isinstance(r, dict)]
        except (OSError, ValueError):
            return []

    def _shadow_state(self):
        if self._shadow is None:
            return [], {}, {}
        try:
            ids, assignments, hosts = self._shadow()
        except (OSError, ValueError):
            return [], {}, {}
        return list(ids), dict(assignments or {}), dict(hosts or {})

    def _inputs(self):
        ps, rows = self.settings(), self._rows()
        ids, assignments, hosts = self._shadow_state()
        return ps, rows, hosts, shadow_load(ids, assignments, hosts, rows)

    # WorkerSlots surface
    def acquire(self, worker: str, owner: str) -> bool:
        """Reserve ``worker`` for one burst job when it fits next to the shadow pipelines there."""
        ps, rows, _, load = self._inputs()
        row = next((r for r in rows if r.get("id") == worker), None)
        st = self._station(worker, row, ps)
        cost = burst_cost(owner, worker, ps)
        with self._lock:
            if not fits_burst(st, len(load.get(worker, ())), cost, ps, busy=worker in self._owners):
                return False
            self._owners[worker] = (owner, cost)
            return True

    def release(self, worker: str, owner: str):
        with self._lock:
            if self._owners.get(worker, (None,))[0] == owner:
                del self._owners[worker]

    def owners(self) -> dict[str, str]:
        with self._lock:
            return {w: o for w, (o, _) in self._owners.items()}

    def bursts(self) -> dict[str, tuple[str, int]]:
        with self._lock:
            return dict(self._owners)

    def can_start(self, worker: str, owner: str) -> bool:
        """Whether ``acquire(worker, owner)`` would succeed now (does not reserve)."""
        ps, rows, _, load = self._inputs()
        row = next((r for r in rows if r.get("id") == worker), None)
        st = self._station(worker, row, ps)
        with self._lock:
            return fits_burst(st, len(load.get(worker, ())), burst_cost(owner, worker, ps), ps,
                              busy=worker in self._owners)

    def blocked_reason(self, worker: str, owner: str) -> dict | None:
        """``can_start`` 為假時說明原因（控制台計劃 P0-6）：

        - ``memory``：工作站回報的即時可用記憶體扣掉安全底線後放不下（與影子無關）；
        - ``shadow``：影子管道佔去預算（輕量站有任何一條影子即滿）；
        - ``busy``：已有一項篩選／調優。
        判斷順序與 ``fits_burst`` 相同，不改任何門檻。
        """
        ps, rows, _, load = self._inputs()
        row = next((r for r in rows if r.get("id") == worker), None)
        st = self._station(worker, row, ps)
        count, cost = len(load.get(worker, ())), burst_cost(owner, worker, ps)
        with self._lock:
            busy = worker in self._owners
        base = {"shadow_count": count, "cost_mib": cost, "live_free_mib": st.get("live_free_mib"),
                "free_floor_mib": st.get("free_floor_mib"), "budget_mib": st.get("budget_mib")}
        if busy:
            return {**base, "reason": "busy"}
        if not live_fits(st, cost):
            return {**base, "reason": "memory"}
        if st["light"]:
            return {**base, "reason": "shadow"} if count else None
        if count * ps["cost_mib"]["shadow_pipeline"] + cost > st["budget_mib"]:
            return {**base, "reason": "shadow" if count else "memory"}
        return None

    def shadow_full(self, worker: str) -> bool:
        """The station is idle of burst jobs but its shadow pipelines leave no room for one."""
        with self._lock:
            if worker in self._owners:
                return False
        return not self.can_start(worker, "optimize")

    def snapshot(self) -> list[dict]:
        """Per-station usage now: budget, shadow pipelines actually running there, burst job held."""
        ps, rows, hosts, load = self._inputs()
        rows_by_id = {r.get("id"): r for r in rows}
        ids = [LOCAL] + sorted(w for w, h in hosts.items() if getattr(h, "enabled", False))
        ids += sorted(w for w in set(load) | set(self.bursts()) if w not in ids)
        bursts = self.bursts()
        out = []
        for w in ids:
            st = self._station(w, rows_by_id.get(w), ps)
            out.append({**_usage(st, len(load.get(w, ())), ps, bursts.get(w)),
                        "pipelines": sorted(load.get(w, ())),
                        "usable": w == LOCAL or usable(rows_by_id.get(w))})
        return out

    def plan(self, ids, assignments, hosts, rows, *, caps=None) -> dict:
        return plan_rebalance(ids, assignments, hosts, rows, self.settings(), caps=caps, bursts=self.bursts(),
                              local_total=self.local_total(), local_free=self.local_free())
