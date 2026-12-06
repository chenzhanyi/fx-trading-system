"""Compute ledger (算力池): budgets, light slots, shadow priority, placement and the rebalance planner."""
from __future__ import annotations

import copy
import json
import threading
import time
from types import SimpleNamespace

import pytest

from fx import compute_pool as cp
from fx.compute_pool import LOCAL, ComputePool, plan_rebalance, pool_settings

GIB = 1024 ** 3


def _host(wid, enabled=True):
    return SimpleNamespace(id=wid, enabled=enabled)


def _cfg(**pool):
    base = {"reserve_mib": 1000, "default_memory_mib": 3000,
            "cost_mib": {"shadow_pipeline": 500, "screen_process": 1000, "optimize_job": 1000},
            "hosts": {LOCAL: {"memory_mib": 5000}}}
    for key, value in pool.items():
        if key == "hosts":
            base["hosts"] = {**base["hosts"], **value}
        else:
            base[key] = value
    return {"compute_pool": base, "screen": {"workers": 2}}


def _row(wid, state="ready", **extra):
    return {"id": wid, "state": state, **extra}


def _pool(cfg=None, rows=(), ids=(), assignments=None, hosts=None):
    state = {"ids": list(ids), "assignments": dict(assignments or {}), "rows": list(rows)}
    hosts = hosts if hosts is not None else {r["id"]: _host(r["id"]) for r in rows}
    pool = ComputePool(settings=lambda: cfg or _cfg(), inventory=lambda: state["rows"],
                       shadow=lambda: (state["ids"], state["assignments"], hosts))
    return pool, state


# ── budgets ────────────────────────────────────────────────────────────────────
def test_budget_from_probe_then_config_then_default():
    ps = pool_settings(_cfg(hosts={"win": {"memory_mib": 9000, "reserve_mib": 2000}}))
    top = cp.station("win", _row("win", total_physical_bytes=16 * GIB), ps)
    assert (top["total_mib"], top["budget_mib"], top["memory_source"]) == (16384, 14384, "probe")
    nested = cp.station("win", _row("win", admission={"ok": True, "total_physical_bytes": 8 * GIB}), ps)
    assert nested["total_mib"] == 8192 and nested["memory_source"] == "probe"
    bad = cp.station("win", _row("win", total_physical_bytes="lots"), ps)
    assert (bad["total_mib"], bad["budget_mib"], bad["memory_source"]) == (9000, 7000, "config")
    other = cp.station("other", None, ps)
    assert (other["total_mib"], other["budget_mib"], other["memory_source"]) == (3000, 2000, "default")


def test_local_memory_override_and_detection():
    ps = pool_settings(_cfg())
    assert cp.station(LOCAL, None, ps)["budget_mib"] == 4000            # configured override wins
    ps = pool_settings(_cfg(hosts={LOCAL: {}}))
    detected = cp.station(LOCAL, None, ps, local_total=12000)
    assert (detected["budget_mib"], detected["memory_source"]) == (11000, "local")
    assert cp.local_memory_mib() > 0


def test_settings_validation_and_screen_cost():
    with pytest.raises(ValueError):
        pool_settings({"compute_pool": {"cost_mib": {"nope": 1}}})
    with pytest.raises(ValueError):
        pool_settings({"compute_pool": {"hosts": {"w": {"light": "yes"}}}})
    with pytest.raises(ValueError):
        pool_settings({"compute_pool": {"reserve_mib": -1}})
    ps = pool_settings(_cfg())
    assert cp.burst_cost("screen", LOCAL, ps) == 2000                  # screen.workers × per process
    assert cp.burst_cost("screen", "win", ps) == 1000                  # remote dispatches one at a time
    assert cp.burst_cost("optimize", "win", ps) == 1000
    assert pool_settings({})["cost_mib"] == cp.DEFAULTS["cost_mib"]


def test_invalid_config_falls_back_to_defaults_and_reports():
    pool = ComputePool(settings=lambda: {"compute_pool": {"reserve_mib": "x"}})
    assert pool.acquire("w", "screen") and pool.config_error and "reserve_mib" in pool.config_error


# ── ledger: bursts vs shadow ───────────────────────────────────────────────────
def test_one_burst_per_station_and_release():
    pool, _ = _pool(rows=[_row("win")])
    assert pool.acquire("win", "screen")
    assert not pool.acquire("win", "optimize") and pool.owners() == {"win": "screen"}
    pool.release("win", "optimize")                       # wrong owner: no effect
    assert pool.owners() == {"win": "screen"}
    pool.release("win", "screen")
    assert pool.owners() == {} and pool.acquire("win", "optimize")


def test_shadow_has_priority_burst_queues_until_room():
    # win: default 3000 − 1000 = 2000 MiB; two pipelines use 1000, a remote screen needs 1000 → fits.
    pool, state = _pool(rows=[_row("win")], ids=["p1", "p2"], assignments={"p1": "win", "p2": "win"})
    assert pool.can_start("win", "screen")
    state["ids"].append("p3")
    state["assignments"]["p3"] = "win"                    # 1500 + 1000 > 2000
    assert not pool.can_start("win", "screen") and not pool.acquire("win", "screen")
    assert pool.owners() == {} and pool.shadow_full("win")
    state["ids"].remove("p3")
    assert pool.acquire("win", "screen")


def test_light_station_is_one_exclusive_slot():
    pool, state = _pool(rows=[_row("office", resource_profile="light", total_physical_bytes=64 * GIB)])
    assert pool.acquire("office", "screen")
    pool.release("office", "screen")
    state["ids"].append("p1")
    state["assignments"]["p1"] = "office"
    assert not pool.acquire("office", "screen")           # its shadow pipeline holds the slot
    snap = {s["id"]: s for s in pool.snapshot()}
    assert snap["office"]["light"] and snap["office"]["shadow"] == 1 and snap["office"]["pipelines"] == ["p1"]


def test_configured_light_without_probe_profile():
    ps = pool_settings(_cfg(hosts={"office": {"light": True}}))
    st = cp.station("office", _row("office", state="offline"), ps)
    assert st["light"] and not cp.fits_shadow(st, 1, ps) and cp.fits_shadow(st, 0, ps)
    assert not cp.fits_shadow(st, 0, ps, burst=True)


def test_down_or_disabled_station_counts_on_mac():
    rows = [_row("win", state="offline"), _row("ok")]
    hosts = {"win": _host("win"), "ok": _host("ok"), "off": _host("off", enabled=False)}
    load = cp.shadow_load(["a", "b", "c", "d", "e"],
                          {"a": "win", "b": "ok", "c": "off", "d": "gone"}, hosts, rows)
    assert load == {LOCAL: ["a", "c", "d", "e"], "ok": ["b"]}
    pool, _ = _pool(cfg=_cfg(hosts={LOCAL: {"memory_mib": 3500}}), rows=rows, ids=["a", "c", "d", "e"],
                    assignments={"a": "win"}, hosts=hosts)
    # Mac: 2500 MiB budget, four fallback pipelines use 2000, local screen needs 2000 → queued.
    assert not pool.acquire(LOCAL, "screen")


def test_pool_is_thread_safe_one_winner():
    pool, _ = _pool(rows=[_row("win")])
    wins = []
    barrier = threading.Barrier(8)

    def grab(i):
        barrier.wait()
        if pool.acquire("win", f"screen{i}" if i else "screen"):
            wins.append(i)
    threads = [threading.Thread(target=grab, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(wins) == 1


def test_plain_pool_behaves_like_old_slots():
    pool = ComputePool()
    assert pool.acquire("office", "screen") and not pool.acquire("office", "optimize")
    assert pool.acquire(LOCAL, "optimize") and pool.owners() == {"office": "screen", LOCAL: "optimize"}


# ── shadow placement ───────────────────────────────────────────────────────────
def test_choose_station_prefers_windows_spreads_then_mac_then_none():
    ps = pool_settings(_cfg(hosts={"office": {"light": True}}))
    rows = [_row("big", total_physical_bytes=4000 * 1024 ** 2), _row("office")]   # big: 3000 MiB → 6 pipelines
    hosts = {"big": _host("big"), "office": _host("office")}
    load, placed = {}, []
    for _ in range(16):
        wid, why = cp.choose_shadow_station(rows, hosts, load, ps)
        if wid is None:
            break
        load.setdefault(wid, []).append(len(placed))
        placed.append(wid)
    # big first (tie on count, lower share), office's single slot second, then big fills, then Mac (4000/500 = 8).
    assert placed[:2] == ["big", "office"]
    assert placed.count("big") == 6 and placed.count("office") == 1 and placed.count(LOCAL) == 8
    assert "Mac" in why


def test_choose_station_skips_unusable_and_light_with_burst():
    ps = pool_settings(_cfg(hosts={"office": {"light": True}}))
    hosts = {w: _host(w) for w in ("paused", "nomem", "office")}
    rows = [_row("paused", client={"accepting": False}), _row("nomem", admission={"ok": False}), _row("office")]
    assert cp.choose_shadow_station(rows, hosts, {}, ps, bursts={"office": ("screen", 1000)})[0] == LOCAL
    assert cp.choose_shadow_station(rows, hosts, {}, ps)[0] == "office"


def test_shadow_placement_ignores_burst_on_normal_station():
    ps = pool_settings(_cfg())
    rows = [_row("win")]
    wid, _ = cp.choose_shadow_station(rows, {"win": _host("win")}, {"win": ["a", "b", "c"]}, ps,
                                      bursts={"win": ("screen", 1000)})
    assert wid == "win"                                   # 4 × 500 ≤ 2000 even with a screening job there


# ── rebalance planner ──────────────────────────────────────────────────────────
def _plan(ids, assignments, rows, hosts=None, cfg=None, **kw):
    hosts = hosts if hosts is not None else {r["id"]: _host(r["id"]) for r in rows}
    return plan_rebalance(ids, assignments, hosts, rows, pool_settings(cfg or _cfg()), **kw)


def test_plan_sticky_when_balanced():
    rows = [_row("w1"), _row("w2")]
    plan = _plan(["a", "b", "c"], {"a": "w1", "b": "w2", "c": "w1"}, rows)
    assert plan["moves"] == [] and plan["unplaced"] == []
    assert {s["id"]: s["shadow"] for s in plan["stations"]} == {LOCAL: 0, "w1": 2, "w2": 1}


def test_plan_evacuates_offline_station():
    rows = [_row("w1", state="offline"), _row("w2")]
    plan = _plan(["a", "b"], {"a": "w1", "b": "w2"}, rows)
    assert plan["moves"] == [{"pipeline": "a", "from": "w1", "to": "w2", "reason": "工作站離線或未就緒"}]


def test_plan_evacuates_to_mac_when_no_windows_room_and_reports_unplaced():
    rows = [_row("w1", state="offline")]
    plan = _plan(["a"], {"a": "w1"}, rows)
    assert plan["moves"] == [{"pipeline": "a", "from": "w1", "to": LOCAL, "reason": "工作站離線或未就緒"}]
    full = _cfg(hosts={LOCAL: {"memory_mib": 1000}})                      # Mac budget 0
    plan = _plan(["a"], {"a": "w1"}, rows, cfg=full)
    assert plan["moves"] == [] and plan["unplaced"][0]["pipeline"] == "a"


def test_plan_new_empty_station_gets_load_with_minimal_moves():
    rows = [_row("w1", total_physical_bytes=8000 * 1024 ** 2), _row("w2", total_physical_bytes=8000 * 1024 ** 2)]
    ids = [f"p{i}" for i in range(6)]
    plan = _plan(ids, {p: "w1" for p in ids}, rows)
    assert len(plan["moves"]) == 3 and {m["to"] for m in plan["moves"]} == {"w2"}
    assert all(m["reason"].startswith("分散負載") for m in plan["moves"])
    assert {s["id"]: s["shadow"] for s in plan["stations"]} == {LOCAL: 0, "w1": 3, "w2": 3}


def test_plan_moves_mac_load_to_windows_but_not_back():
    rows = [_row("w1")]
    plan = _plan(["a", "b", "c"], {}, rows)                            # all on the Mac
    assert [m["to"] for m in plan["moves"]] == ["w1"]                  # 3/0 → 2/1
    plan = _plan(["a", "b", "c"], {p: "w1" for p in "abc"}, rows)
    assert plan["moves"] == []                                         # never moved to the Mac for balance


def test_plan_never_moves_onto_unusable_station():
    rows = [_row("w1", total_physical_bytes=8000 * 1024 ** 2), _row("paused", client={"accepting": False}),
            _row("nomem", admission={"ok": False}), _row("checking", state="checking"),
            _row("down", state="offline")]
    ids = [f"p{i}" for i in range(6)]
    plan = _plan(ids, {p: "w1" for p in ids}, rows)
    assert plan["moves"] == []
    assert {s["id"]: s["usable"] for s in plan["stations"]}["paused"] is False


def test_plan_over_budget_and_light_eviction():
    cfg = _cfg(hosts={"office": {"light": True}})
    rows = [_row("w1"), _row("office")]                               # w1: 2000 MiB → 4 pipelines
    ids = ["a", "b", "c", "d", "e", "f"]
    assignments = {**{p: "w1" for p in "abcde"}, "f": "office"}
    plan = _plan(ids, assignments, rows, cfg=cfg)
    assert plan["moves"] == [{"pipeline": "e", "from": "w1", "to": LOCAL, "reason": "工作站記憶體預算不足"}]
    plan = _plan(["a", "b"], {"a": "office", "b": "office"}, rows, cfg=cfg)
    assert plan["moves"] == [{"pipeline": "b", "from": "office", "to": "w1",
                              "reason": "低用量工作站同時只能運行一項"}]


def test_plan_respects_optional_caps_and_light_burst():
    cfg = _cfg(hosts={"office": {"light": True}})
    rows = [_row("w1"), _row("office")]
    plan = _plan(["a", "b", "c"], {}, rows, cfg=cfg, caps={"w1": 1}, bursts={"office": ("screen", 1000)})
    assert [m["to"] for m in plan["moves"]] == ["w1"]                 # office busy with a burst, w1 capped at 1


def test_plan_is_deterministic_and_id_tracks_inputs():
    rows = [_row("w2"), _row("w1")]
    ids = ["c", "a", "b", "d"]
    one = _plan(ids, {}, rows)
    two = _plan(list(reversed(ids)), {}, list(reversed(rows)))
    assert one == two and one["moves"]
    assert _plan(ids, {"a": "w1"}, rows)["plan_id"] != one["plan_id"]


def test_plan_removed_or_disabled_station():
    rows = [_row("w1")]
    hosts = {"w1": _host("w1"), "off": _host("off", enabled=False)}
    plan = _plan(["a", "b"], {"a": "off", "b": "gone"}, rows, hosts=hosts)
    assert {m["pipeline"]: (m["to"], m["reason"]) for m in plan["moves"]} == {
        "a": ("w1", "工作站已停用"), "b": ("w1", "工作站已不在設定中")}


# ── screening and optimisation through the ledger ──────────────────────────────
def test_screen_job_waits_while_shadow_fills_station(tmp_path):
    from screen_util import make_strategy
    from fx.web.screen_jobs import ScreenJobManager

    root = tmp_path / "strategies"
    make_strategy(root, "sample")
    host = {"id": "win", "state": "ready", "enabled": True}
    pool, state = _pool(rows=[_row("win")], ids=["p1", "p2", "p3"],
                        assignments={"p1": "win", "p2": "win", "p3": "win"})
    started = threading.Event()
    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [host], worker_slots=pool,
                               runner=lambda *a, **k: (started.set(), (1, "done"))[1])
    try:
        rows = {w["id"]: w for w in manager.workers()}
        assert rows["win"]["occupancy"] == "shadow" and rows["win"]["available"] is False
        assert rows["auto"]["available"] is False
        manager.submit("sample", 1, "win")
        assert not started.wait(0.5)
        assert manager.get("sample", 1)["state"] == "queued"
        state["ids"].remove("p3")                              # a pipeline leaves the station
        with manager._condition:
            manager._condition.notify_all()
        assert started.wait(5)
    finally:
        manager.shutdown()


def test_optimizer_waits_with_message_when_shadow_fills_station(tmp_path, monkeypatch):
    from fx.web.optimize_manager import WAITING_FOR_CAPACITY, Optimizer

    pool, state = _pool(rows=[_row("win")], ids=["p1", "p2", "p3"],
                        assignments={"p1": "win", "p2": "win", "p3": "win"})
    jobs = SimpleNamespace(app=SimpleNamespace(runs_dir=tmp_path / "runs"))
    optimizer = Optimizer(jobs, worker_slots=pool)
    batch = {"id": "b1", "created": "2026-11-14", "worker": "win", "status": "queued", "message": ""}
    written, ran = [], threading.Event()
    monkeypatch.setattr(optimizer, "_batches", lambda: [copy.deepcopy(batch)])
    monkeypatch.setattr(optimizer, "_write", lambda b: written.append(b["message"]))
    monkeypatch.setattr(optimizer, "_run_batch", lambda b: ran.set())
    try:
        with optimizer.lock:
            optimizer._ensure_thread()
        for _ in range(100):
            if written:
                break
            time.sleep(0.01)
        assert written == [WAITING_FOR_CAPACITY] and not ran.is_set() and pool.owners() == {}
        state["ids"].remove("p3")
        optimizer.wake.set()
        assert ran.wait(5) and pool.owners() == {"win": "optimize"}
    finally:
        optimizer.close()


# ── shadow page: 「自動委派」 preview and confirm ───────────────────────────────
def test_shadow_page_auto_assign_preview_and_apply(tmp_path):
    import shutil
    import subprocess

    from test_console import DOM_SHIM, STATIC_DIR

    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node")
    data = {
        "/api/shadow": [{"config": {"id": "pa", "strategy": "s", "version": 1, "symbol": "EURUSD", "timeframe": "M15",
                                    "source": "demo", "initial_balance": 1000}, "status": {"state": "current"}}],
        "/api/shadow/workers": {"workers": [{"id": "w2", "hostname": "MT4-PC", "state": "ready", "enabled": True}],
                                "assignments": {"pa": "w1"}, "deploy_supported": False, "pool_error": None,
                                "pool": [{"id": "local", "used_mib": 1229, "budget_mib": 6144, "shadow": 3,
                                          "burst": "screen", "light": False},
                                         {"id": "w2", "used_mib": 0, "budget_mib": 10240, "shadow": 0,
                                          "burst": None, "light": False, "live_free_mib": 3482}]},
        "/api/shadow/_auto": None,
    }
    plan = {"plan_id": "abc", "applied": False, "unplaced": [],
            "moves": [{"pipeline": "pa", "from": "w1", "to": "w2", "reason": "工作站離線或未就緒"}],
            "stations": [{"id": "local", "used_mib": 0, "budget_mib": 6144, "shadow": 0, "before": 0, "usable": True},
                         {"id": "w2", "used_mib": 400, "budget_mib": 10240, "shadow": 1, "before": 0, "usable": True}]}
    script = DOM_SHIM + r"""
const handlers = new Map();
El_.prototype.addEventListener = function (type, fn) { handlers.set(this, Object.assign(handlers.get(this) || {}, { [type]: fn })); };
Node.prototype.querySelector = () => null; Node.prototype.querySelectorAll = () => [];
""" + (STATIC_DIR / "js" / "common.js").read_text(encoding="utf-8") + (STATIC_DIR / "js" / "shadow.js").read_text(
        encoding="utf-8") + f"""
const DATA = {json.dumps(data, ensure_ascii=False)}, PLAN = {json.dumps(plan, ensure_ascii=False)};
const posts = [];
FX.get = async (path) => DATA[path];
FX.post = async (path, body) => {{ posts.push([path, body]); return body.apply ? {{ ...PLAN, applied: true }} : PLAN; }};
FX.setTitle = () => {{}};
const text = (n) => n.nodeType === 3 ? n.data : (n.childNodes || []).map(text).join("|");
const find = (n, label) => {{ if (n.tagName === "button" && text(n) === label) return n;
  for (const c of n.childNodes || []) {{ const f = find(c, label); if (f) return f; }} return null; }};
const tick = () => new Promise((r) => setTimeout(r, 20));
(async () => {{
  const main = document.createElement("main");
  const view = FX.views.shadow(main);
  await tick();
  const out = {{ first: text(main) }};
  await handlers.get(find(main, "自動委派")).click();
  await tick();
  out.preview = text(main);
  await handlers.get(find(main, "確認套用")).click();
  await tick();
  out.applied = text(main);
  out.posts = posts;
  view.destroy();
  console.log(JSON.stringify(out));
}})();
"""
    p = tmp_path / "t.js"
    p.write_text(script, encoding="utf-8")
    r = subprocess.run([node, str(p)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert "自動委派" in out["first"] and "Mac 已用 1.2 / 6.0 GiB · 影子 3 · 篩選 1" in out["first"]
    assert "已用 0.0 / 10.0 GiB · 可用 3.4 GiB · 影子 0" in out["first"]
    assert all(word in out["preview"] for word in ("改派到", "MT4-PC", "工作站離線或未就緒", "確認套用", "取消"))
    assert "已改派 1 條管道" in out["applied"]
    assert out["posts"] == [["/api/shadow/rebalance", {"apply": False}],
                            ["/api/shadow/rebalance", {"apply": True, "plan_id": "abc"}]]
    for page in (out["first"], out["preview"]):                # copy rules: no request paths shown to users
        assert "/api/" not in page


def test_shadow_page_projection_failure_and_raw_diagnostic(tmp_path):
    import shutil
    import subprocess

    from test_console import DOM_SHIM, STATIC_DIR

    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node")
    script = DOM_SHIM + r"""
Object.defineProperties(El_.prototype, {
  firstElementChild: { get() { return this.childNodes.find((node) => node.nodeType === 1); } },
});
El_.prototype.querySelectorAll = () => [];
El_.prototype.querySelector = () => null;
""" + (STATIC_DIR / "js" / "common.js").read_text(encoding="utf-8") + (STATIC_DIR / "js" / "shadow.js").read_text(encoding="utf-8") + r'''
FX.setTitle = () => {};
FX.fmtTime = (value) => value || "—";
FX.get = async (path) => {
  if (path === "/api/shadow") return [{ config: { id: "p1", strategy: "demo", version: 1,
    symbol: "EURUSD", timeframe: "M5", source: "primary" }, status: { state: "error", error: "fixture 無法讀取行情賬本" } }];
  if (path === "/api/shadow/p1") return { config: { id: "p1", strategy: "demo", version: 1,
    symbol: "EURUSD", timeframe: "M5", source: "primary", spec: { digits: 5 } }, status: { state: "current" }, trades: [] };
  if (path === "/api/shadow/workers" || path === "/api/shadow/_auto") return null;
  if (path === "/api/projection/shadow") throw new Error("projection fixture unavailable");
  throw new Error("unexpected request " + path);
};
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};
const walk = (node) => [node, ...(node.childNodes || []).flatMap(walk)];
const text = (node) => walk(node).filter((child) => child.nodeType === 3).map((child) => child.data).join("");
(async () => {
  const main = document.createElement("main");
  const view = FX.views.shadow(main);
  await new Promise(setImmediate);
  const failure = text(main);
  view.destroy();
  const detailMain = document.createElement("main");
  const detailView = FX.views.shadow(detailMain, "p1");
  await new Promise(setImmediate);
  const detailFailure = text(detailMain);
  detailView.destroy();
  FX.get = async (path) => {
    if (path === "/api/shadow") return [{ config: { id: "empty", strategy: "demo", version: 1,
      symbol: "EURUSD", timeframe: "M5", source: "primary" }, status: { state: "current" } }];
    if (path === "/api/shadow/workers" || path === "/api/shadow/_auto") return null;
    if (path === "/api/projection/shadow") return { panels: { shadow: { pipelines: [{ id: "empty", state: "normal",
      last_source: null, last_qualified_m1_at: null }] } } };
    throw new Error("unexpected request " + path);
  };
  const emptyMain = document.createElement("main");
  const emptyView = FX.views.shadow(emptyMain);
  await new Promise(setImmediate);
  console.log(JSON.stringify({ failure, detailFailure, empty: text(emptyMain), known: FX.reasonLabel("SHADOW_LEDGER_BUSY", "SHADOW_LEDGER_BUSY") }));
  emptyView.destroy();
})();
'''
    p = tmp_path / "shadow_projection.js"
    p.write_text(script, encoding="utf-8")
    r = subprocess.run([node, str(p)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert "來源狀態讀取失敗" in out["failure"]
    assert "來源狀態未知" not in out["failure"]
    assert "尚無合格來源記錄" not in out["failure"]
    assert "fixture 無法讀取行情賬本" in out["failure"]
    assert "來源狀態讀取失敗" in out["detailFailure"]
    assert "projection fixture unavailable" not in out["detailFailure"]
    assert "尚無合格來源記錄" in out["empty"]
    assert out["known"] == "管道賬本忙碌"


# ── live free memory (headroom for new work) ───────────────────────────────────
MT4_FREE = int(3.4 * GIB)          # what windows-mt4 actually reported: 3481 MiB free physical


def _live_cfg(**hosts):
    hosts = {"mt4": {"memory_mib": 65536}, **hosts}                       # static budget alone would allow ~160
    hosts.setdefault(LOCAL, {"memory_mib": 5000})["live_check"] = True
    cfg = _cfg(hosts=hosts)
    cfg["compute_pool"]["cost_mib"]["shadow_pipeline"] = 400
    cfg["compute_pool"]["free_floor_mib"] = 1536
    return cfg


def _mt4(free=MT4_FREE, **extra):
    admission = {"ok": True, "reason": None, "required_physical_bytes": 0, "required_commit_bytes": 0}
    if free is not None:
        admission["physical_available_bytes"] = free
    return _row("mt4", admission=admission, **extra)


def test_station_reports_live_free_and_floor():
    ps = pool_settings(_live_cfg(mt4={"memory_mib": 8192, "free_floor_mib": 2048}))
    st = cp.station("mt4", _mt4(), ps)
    assert (st["live_free_mib"], st["free_floor_mib"]) == (3481, 2048)
    assert cp.station("mt4", _mt4(free=None), ps)["live_free_mib"] is None
    assert cp.station(LOCAL, None, ps, local_free=2500)["live_free_mib"] == 2500


def test_live_headroom_limits_new_placements_within_one_pass():
    ps = pool_settings(_live_cfg())
    rows, hosts = [_mt4()], {"mt4": _host("mt4")}
    load, pending, placed = {"mt4": ["running1"]}, {}, []    # running work is already inside the free figure
    for _ in range(8):
        wid, _ = cp.choose_shadow_station(rows, hosts, load, ps, local_free=None, pending=pending)
        load.setdefault(wid, []).append(len(placed))
        pending[wid] = pending.get(wid, 0) + 400
        placed.append(wid)
    # (3481 − 1536) // 400 = 4 new pipelines on mt4, the rest overflow to the Mac.
    assert placed == ["mt4"] * 4 + [LOCAL] * 4


def test_missing_live_metric_falls_back_to_static_budget():
    ps = pool_settings(_live_cfg(mt4={"memory_mib": 2600}))           # static: 1600 MiB → 4 pipelines
    rows, hosts = [_mt4(free=None)], {"mt4": _host("mt4")}
    load = {"mt4": [1, 2, 3]}
    assert cp.choose_shadow_station(rows, hosts, load, ps, local_free=None)[0] == "mt4"
    load["mt4"].append(4)
    assert cp.choose_shadow_station(rows, hosts, load, ps, local_free=None)[0] == LOCAL


def test_planner_respects_live_headroom_for_balance():
    ids = [f"p{i:02}" for i in range(10)]
    plan = _plan(ids, {}, [_mt4()], cfg=_live_cfg(), local_free=None)    # all ten on the Mac
    assert len(plan["moves"]) == 4 and {m["to"] for m in plan["moves"]} == {"mt4"}   # count rule alone: 5


def test_planner_charges_only_new_work_and_never_double_counts():
    # Six pipelines of an offline station already run on the Mac (fallback). mt4 can take four new ones;
    # the other two stay on the Mac even though the Mac reports almost no free memory, because they
    # already run there. Six pipelines running on mt4 itself would not reduce its headroom either.
    rows = [_mt4(), _row("down", state="offline")]
    ids = [f"p{i}" for i in range(6)]
    plan = _plan(ids, {p: "down" for p in ids}, rows, cfg=_live_cfg(down={"memory_mib": 65536}), local_free=10)
    targets = [m["to"] for m in plan["moves"]]
    assert targets.count("mt4") == 4 and targets.count(LOCAL) == 2 and plan["unplaced"] == []
    on_mt4 = [f"q{i}" for i in range(6)]
    plan = _plan(on_mt4 + ["new"], {**{q: "mt4" for q in on_mt4}, "new": "down"}, rows,
                 cfg=_live_cfg(down={"memory_mib": 65536}), local_free=10)
    assert {m["pipeline"]: m["to"] for m in plan["moves"]} == {"new": "mt4"}


def test_burst_refused_when_live_free_below_cost_plus_floor():
    pool, state = _pool(cfg=_live_cfg(), rows=[_mt4(free=2000 * 1024 ** 2)])
    assert not pool.can_start("mt4", "screen") and not pool.acquire("mt4", "screen")   # 1000 + 1536 > 2000
    state["rows"][:] = [_mt4(free=3000 * 1024 ** 2)]
    assert pool.acquire("mt4", "screen")
    mac = ComputePool(settings=lambda: _live_cfg(), local_free=lambda: 3000)
    assert not mac.acquire(LOCAL, "screen")                                          # 2 × 1000 + 1536 > 3000
    mac = ComputePool(settings=lambda: _live_cfg(), local_free=lambda: None)
    assert mac.acquire(LOCAL, "screen")
    snap = {s["id"]: s for s in pool.snapshot()}
    assert snap["mt4"]["live_free_mib"] == 3000


def test_vm_stat_parsing(monkeypatch):
    sample = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:      100.\n"
              "Pages active:    5000.\nPages inactive:  200.\nPages speculative:  20.\n")
    monkeypatch.setattr(cp.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=sample))
    assert cp._vm_stat_available_mib() == 320 * 16384 // 1024 ** 2
    monkeypatch.setattr(cp.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="garbage"))
    assert cp._vm_stat_available_mib() is None


def test_mac_live_check_is_off_by_default():
    ps = pool_settings(_cfg())
    assert cp.station(LOCAL, None, ps, local_free=10)["live_free_mib"] is None
    mac = ComputePool(settings=lambda: _cfg(), local_free=lambda: 10)
    assert mac.acquire(LOCAL, "screen")


# ── concurrent Windows screening ───────────────────────────────────────────────
def _dual_cfg(**mt4):
    return _live_cfg(mt4={"memory_mib": 16000, "screen_slots": 2, **mt4})


def test_screen_free_floor_applies_only_to_screening_on_the_configured_station():
    cfg = _dual_cfg(screen_free_floor_mib=384)
    cfg["compute_pool"]["cost_mib"].update(screen_process=1024, optimize_job=1024)
    home = _mt4(free=2432 * cp.MIB)
    other = {**home, "id": "other"}
    pool, state = _pool(cfg, rows=[home, other], ids=["p"], assignments={"p": "mt4"})

    assert pool.available_slots("mt4", "screen") == 2
    assert pool.available_slots("other", "screen") == 0
    assert pool.blocked_reason("mt4", "optimize")["free_floor_mib"] == 1536
    assert pool.acquire("mt4", "screen", "first") and pool.acquire("mt4", "screen", "second")
    assert not pool.acquire("mt4", "screen", "third")
    pool.release("mt4", "screen", "first")
    pool.release("mt4", "screen", "second")

    state["rows"][0] = _mt4(free=2432 * cp.MIB - 1)
    assert pool.available_slots("mt4", "screen") == 1
    state["rows"][0] = _mt4(free=1408 * cp.MIB - 1)
    assert pool.blocked_reason("mt4", "screen")["free_floor_mib"] == 384
    station = next(row for row in pool.snapshot() if row["id"] == "mt4")
    assert (station["screen_free_floor_mib"], station["free_floor_mib"]) == (384, 1536)
    assert not cp.fits_shadow(station, 1, pool.settings())

    home["admission"]["ok"] = False
    state["rows"][0] = home
    assert pool.available_slots("mt4", "screen") == 0
    with pytest.raises(ValueError, match="screen_free_floor_mib"):
        pool_settings(_dual_cfg(screen_free_floor_mib=-1))


def test_screen_slots_validation_and_exclusive_profiles():
    for value in (True, 0, -1, 1.5, "2"):
        with pytest.raises(ValueError, match="screen_slots"):
            pool_settings(_dual_cfg(screen_slots=value))
    cfg = _dual_cfg()
    cfg["compute_pool"]["hosts"][LOCAL] = {"screen_slots": 8, "memory_mib": 16000}
    ps = pool_settings(cfg)
    assert cp.station(LOCAL, None, ps)["screen_slots"] == 1
    assert cp.station("other", None, ps)["screen_slots"] == 1
    assert cp.station("mt4", None, ps)["screen_slots"] == 2
    assert cp.station("mt4", _mt4(resource_profile="light"), ps)["screen_slots"] == 1
    pool, state = _pool(cfg, rows=[_mt4(free=16 * GIB, resource_profile="light")])
    assert pool.available_slots("mt4", "screen") == 1
    assert pool.acquire("mt4", "screen", "a")
    assert not pool.acquire("mt4", "screen", "b")
    pool.release("mt4", "screen", "a")
    state["ids"].append("shadow")
    state["assignments"]["shadow"] = "mt4"
    assert pool.blocked_reason("mt4", "screen")["reason"] == "shadow"
    assert not pool.acquire("mt4", "screen", "b")


def test_two_screen_winners_release_by_id_and_rebalance_counts():
    row = _mt4(free=12 * GIB)
    pool, _ = _pool(_dual_cfg(), rows=[row])
    assert pool.available_slots("mt4", "screen") == 2
    barrier = threading.Barrier(3)
    winners = []

    def reserve(job):
        barrier.wait()
        if pool.acquire("mt4", "screen", job):
            winners.append(job)

    threads = [threading.Thread(target=reserve, args=(job,)) for job in ("a", "b", "c")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(winners) == 2
    first, second = winners
    assert pool.blocked_reason("mt4", "screen")["reason"] == "busy"
    assert not pool.acquire("mt4", "optimize") and not pool.can_start("mt4", "optimize")
    assert pool.owners() == {"mt4": "screen"} and pool.bursts() == {"mt4": ("screen", 2000)}
    preview = pool.plan([], {}, {"mt4": _host("mt4")}, [row])
    for stations in (pool.snapshot(), preview["stations"]):
        station = next(s for s in stations if s["id"] == "mt4")
        assert (station["screen_slots"], station["burst_count"], station["used_mib"]) == (2, 2, 2000)
    pool.release("mt4", "screen", first)
    assert pool.available_slots("mt4", "screen") == 1
    assert not pool.acquire("mt4", "screen", second) and not pool.acquire("other", "screen", second)
    assert pool.acquire("mt4", "screen", "new")
    pool.release("mt4", "screen", first)       # late duplicate, anonymous and wrong-owner releases
    pool.release("mt4", "screen")
    pool.release("mt4", "optimize", second)
    assert pool.bursts()["mt4"] == ("screen", 2000)
    pool.release("mt4", "screen", second)
    assert pool.bursts()["mt4"] == ("screen", 1000)
    assert not pool.acquire("mt4", "optimize")
    pool.release("mt4", "screen", "new")
    assert pool.acquire("mt4", "optimize")
    assert not pool.acquire("mt4", "screen", first)
    assert not pool.acquire("mt4", "optimize")
    pool.release("mt4", "optimize")
    assert pool.available_slots("mt4", "screen") == 2


def test_cached_or_same_probe_cannot_grant_the_same_live_headroom_twice(monkeypatch):
    older = "2026-12-01T08:58:00+00:00"
    first = "2026-12-01T09:00:00+00:00"
    newer = "2026-12-01T09:00:01+00:00"
    ample = _mt4(free=12 * GIB, last_checked=older)
    one = _mt4(free=2567 * cp.MIB, last_checked=first)
    monkeypatch.setattr(cp.time, "time", lambda: cp.datetime.fromisoformat(first).timestamp() + 0.5)
    cfg = _dual_cfg()
    cfg["compute_pool"]["cost_mib"]["screen_process"] = 1024
    pool, state = _pool(cfg, rows=[ample])
    assert pool.available_slots("mt4", "screen", probe=one) == 1
    assert pool.acquire("mt4", "screen", "a", probe=one)
    for row in (one, ample, {**ample, "last_checked": first}, {**one, "last_checked": newer}):
        state["rows"][:] = [row]
        assert pool.available_slots("mt4", "screen") == 0
        assert pool.blocked_reason("mt4", "screen")["reason"] == "memory"
        assert not pool.acquire("mt4", "screen", "b", probe=row)
    # An increase to exactly the floor plus two costs allows a second job even if a is still staging.
    state["rows"][:] = [_mt4(free=(1536 + 2 * 1024) * cp.MIB, last_checked="2026-12-01T09:00:02+00:00")]
    assert pool.can_start("mt4", "screen") and pool.blocked_reason("mt4", "screen") is None
    assert pool.acquire("mt4", "screen", "b", probe=ample)
    assert pool.bursts()["mt4"] == ("screen", 2048)


def _timed_memory(second, physical, commit):
    row = _mt4(free=physical * cp.MIB, last_checked=f"2026-12-01T09:00:{second:02d}+00:00")
    row["admission"].update(commit_available_bytes=commit * cp.MIB, required_commit_bytes=4096 * cp.MIB)
    return row


@pytest.mark.parametrize(("physical", "commit", "later_physical", "later_commit", "expected"), [
    (3536, 5096, 2536, 4096, True),     # both full estimates reflected, both floors met
    (3536, 5096, 2936, 4696, True),     # 600/400 MiB reflected, reserve only the respective remainder
    (3536, 4596, 2536, 4596, False),    # physical drop cannot count as a commit drop
    (3036, 5096, 3036, 4096, False),    # commit drop cannot count as a physical drop
])
def test_newer_probe_charges_only_unobserved_bytes_per_metric(
        monkeypatch, physical, commit, later_physical, later_commit, expected):
    first = _timed_memory(0, physical, commit)
    monkeypatch.setattr(cp.time, "time", lambda: cp.datetime.fromisoformat(first["last_checked"]).timestamp())
    pool, state = _pool(_dual_cfg(), rows=[first])
    assert pool.acquire("mt4", "screen", "a")
    state["rows"][:] = [_timed_memory(1, later_physical, later_commit)]
    assert pool.can_start("mt4", "screen") is expected
    assert (pool.blocked_reason("mt4", "screen") is None) is expected
    assert pool.acquire("mt4", "screen", "b") is expected


@pytest.mark.parametrize("resource", ["physical", "commit"])
@pytest.mark.parametrize("drop_before_second", [0, 500])
def test_live_drop_is_shared_once_across_multiple_reservations_and_release(monkeypatch, resource, drop_before_second):
    start = {"physical": 16000, "commit": 16000}
    start[resource] = 4036 if resource == "physical" else 5596
    first = _timed_memory(0, **start)
    monkeypatch.setattr(cp.time, "time", lambda: cp.datetime.fromisoformat(first["last_checked"]).timestamp())
    pool, state = _pool(_dual_cfg(screen_slots=3), rows=[first])
    assert pool.acquire("mt4", "screen", "a")
    state["rows"][:] = [_timed_memory(1, **{**start, resource: start[resource] - drop_before_second})]
    assert pool.acquire("mt4", "screen", "b")
    # Both jobs reserved 1000 MiB and only 1000 MiB of total decline is visible. Charging the
    # remaining 1000 MiB leaves the third job 500 MiB short of the station or worker floor.
    state["rows"][:] = [_timed_memory(2, **{**start, resource: start[resource] - 1000})]
    assert not pool.can_start("mt4", "screen") and not pool.acquire("mt4", "screen", "c")
    assert pool.blocked_reason("mt4", "screen")["reason"] == "memory"
    pool.release("mt4", "screen", "b")
    assert pool.available_slots("mt4", "screen") == 1
    assert pool.acquire("mt4", "screen", "c")
    assert pool.bursts() == {"mt4": ("screen", 2000)}


def test_unknown_or_simultaneous_baselines_cannot_exaggerate_an_observed_drop(monkeypatch):
    dispatch = _timed_memory(0, 3536, 4096)
    cached = _timed_memory(0, 2536, 5096)
    monkeypatch.setattr(cp.time, "time", lambda: cp.datetime.fromisoformat(dispatch["last_checked"]).timestamp())
    for baseline in (cached, {**cached, "admission": {"ok": True}}):
        pool, state = _pool(_dual_cfg(), rows=[baseline])
        assert pool.acquire("mt4", "screen", "a", probe=dispatch)
        # The commit margin has increased, but physical may have been at 2536 MiB all along.
        state["rows"][:] = [_timed_memory(1, 2536, 5096)]
        assert not pool.acquire("mt4", "screen", "b")


@pytest.mark.parametrize("report", [{"ok": True, "physical_available_bytes": 2536 * cp.MIB},
                                    {"ok": False, "reason": "commit_low", "physical_available_bytes": 12 * GIB}])
def test_simultaneous_dispatch_and_cached_probe_apply_the_tighter_admission(report):
    stamp = "2026-12-01T09:00:00+00:00"
    healthy = _mt4(free=12 * GIB, last_checked=stamp)
    pool, state = _pool(_dual_cfg(), rows=[_row("mt4", state="checking")])
    assert pool.available_slots("mt4", "screen", probe=healthy) == 2
    assert pool.acquire("mt4", "screen", "a", probe=healthy)
    state["rows"][:] = [{**healthy, "admission": report}]
    assert pool.available_slots("mt4", "screen", probe=healthy) == 0
    assert not pool.acquire("mt4", "screen", "b", probe=healthy)


def test_undated_refusal_keeps_newer_dispatch_ahead_of_old_cache():
    previous = _mt4(free=12 * GIB, last_checked="2026-12-01T08:59:00+00:00")
    healthy = {**previous, "last_checked": "2026-12-01T09:00:00+00:00"}
    pool, state = _pool(_dual_cfg(), rows=[previous])
    assert pool.acquire("mt4", "screen", "a", probe=healthy)
    refused = _row("mt4", admission={"ok": False, "reason": "commit_low"})
    assert not pool.can_start("mt4", "screen", probe=refused)
    assert pool.blocked_reason("mt4", "screen")["reason"] == "memory"
    state["rows"][:] = [{**healthy, "last_checked": "2026-12-01T09:00:01+00:00"}]
    assert pool.can_start("mt4", "screen")


@pytest.mark.parametrize("disabled", [{"state": "disabled", "enabled": False},
                                     {"state": "checking", "research_enabled": False}])
def test_config_change_blocks_second_screen_during_an_inflight_probe(disabled):
    dispatch = _mt4(free=12 * GIB, last_checked="2026-12-01T09:00:00+00:00")
    pool, state = _pool(_dual_cfg(), rows=[dispatch])
    assert pool.acquire("mt4", "screen", "first", probe=dispatch)
    state["rows"][:] = [{"id": "mt4", **disabled}]
    assert not pool.acquire("mt4", "screen", "second", probe=dispatch)
    assert pool.screen_capacity("mt4", probe=dispatch)["blocked"]["reason"] == "unavailable"


def test_idle_inventory_station_reports_configured_slots_without_shadow_provider():
    pool = ComputePool(settings=_dual_cfg, inventory=lambda: [_mt4(free=12 * GIB)])
    station = next(s for s in pool.snapshot() if s["id"] == "mt4")
    assert station["burst_count"] == 0 and station["screen_slots"] == 2


def test_two_screens_obey_static_shadow_budget_and_aggregate_reserved_costs():
    cfg = _dual_cfg(memory_mib=3500)   # 2500 MiB budget, two shadows take 800 MiB
    pool, state = _pool(cfg, rows=[_mt4(free=12 * GIB)], ids=["s", "t"], assignments={"s": "mt4", "t": "mt4"})
    assert pool.available_slots("mt4", "screen") == 1
    assert pool.acquire("mt4", "screen", "a")
    assert pool.blocked_reason("mt4", "screen")["reason"] == "shadow"
    assert not pool.acquire("mt4", "screen", "b")
    state["ids"].clear()
    cfg["compute_pool"]["cost_mib"]["screen_process"] = 1200
    assert pool.acquire("mt4", "screen", "b")
    assert pool.bursts()["mt4"] == ("screen", 2200)
    station = next(s for s in pool.snapshot() if s["id"] == "mt4")
    assert station["used_mib"] == 2200 and station["burst_count"] == 2


@pytest.mark.parametrize("resource", ["physical", "commit"])
def test_second_slot_checks_worker_minimums_on_the_projected_reading(resource):
    row = _mt4(free=16 * GIB)
    row["admission"].update(required_physical_bytes=8 * GIB, required_commit_bytes=4 * GIB,
                            commit_available_bytes=10 * GIB)
    row["admission"][f"{resource}_available_bytes"] = row["admission"][f"required_{resource}_bytes"] + 999 * cp.MIB
    pool, _ = _pool(_dual_cfg(), rows=[row])
    assert pool.available_slots("mt4", "screen") == 1
    assert pool.acquire("mt4", "screen", "a")
    assert not pool.can_start("mt4", "screen") and not pool.acquire("mt4", "screen", "b")
    assert pool.blocked_reason("mt4", "screen")["reason"] == "memory"


@pytest.mark.parametrize("row", [None, _row("mt4"), _mt4(free=None),
                                 _row("mt4", admission={"physical_available_bytes": 16 * GIB}),
                                 _row("mt4", admission={"ok": True, "physical_available_bytes": 16 * GIB,
                                                        "required_commit_bytes": 4 * GIB})])
def test_older_workers_without_live_admission_use_only_one_slot(row):
    pool, _ = _pool(_dual_cfg(), rows=[row] if row else [])
    assert pool.available_slots("mt4", "screen") == 1
    assert pool.acquire("mt4", "screen")
    assert not pool.acquire("mt4", "screen") and not pool.acquire("mt4", "screen", "b")
    assert pool.bursts()["mt4"] == ("screen", 1000)


@pytest.mark.parametrize(("change", "reason"), [({"state": "offline"}, "unavailable"),
                                                ({"client": {"accepting": False}}, "unavailable"),
                                                ({"research_enabled": False}, "unavailable"),
                                                ({"admission": {"ok": False, "reason": "commit_low"}}, "memory")])
def test_worker_refusal_blocks_additional_screen(change, reason):
    row = _mt4(free=16 * GIB)
    pool, state = _pool(_dual_cfg(), rows=[row])
    assert pool.acquire("mt4", "screen", "a")
    state["rows"][:] = [{**row, **change}]
    assert pool.blocked_reason("mt4", "screen")["reason"] == reason
    assert not pool.acquire("mt4", "screen", "b")


def test_second_screen_on_an_older_worker_is_reported_busy_not_memory():
    pool, _ = _pool(_dual_cfg(), rows=[_row("mt4")])
    assert pool.acquire("mt4", "screen", "a")
    assert pool.blocked_reason("mt4", "screen")["reason"] == "busy"


def test_drop_from_a_newly_started_shadow_pipeline_is_not_credited_to_screening(monkeypatch):
    start = _timed_memory(0, 3736, 16000)
    monkeypatch.setattr(cp.time, "time", lambda: cp.datetime.fromisoformat(start["last_checked"]).timestamp())
    pool, state = _pool(_dual_cfg(screen_slots=3), rows=[start])
    assert pool.acquire("mt4", "screen", "a")
    # A shadow pipeline (400 MiB) starts on the station; the probe shows exactly its drop.
    state["ids"][:] = ["p"]
    state["assignments"]["p"] = "mt4"
    state["rows"][:] = [_timed_memory(1, 3336, 16000)]
    assert not pool.can_start("mt4", "screen")
    assert pool.blocked_reason("mt4", "screen")["reason"] == "memory"
    # The same drop without a new shadow pipeline is the screening job's own consumption.
    state["ids"][:] = []
    assert pool.can_start("mt4", "screen")
