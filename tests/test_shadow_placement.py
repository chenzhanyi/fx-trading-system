"""Only generated operational telemetry. No station, prices, strategy results or live directories."""
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from fx.edge.outbox import iso
from fx.shadow import placement as p, placement_sampler as sampler, placement_store as store

MIDNIGHT = int(p.epoch("2021-02-02T22:00:00Z"))
NOW = MIDNIGHT + 7200
SHA = "a" * 64
SESSION = {"week_open": "Sun 17:00", "week_close": "Fri 17:00", "daily_break": None}
# Short synthetic observation window; production suggestion is asserted separately.
CFG = {**p.policy(), "history_open_days": 1, "profile_open_days": 1, "sample_s": 60,
       "fresh_s": 150, "gap_free_open_hours": 1}


def candidate(name="alpha", **values):
    return {"pipeline": name, "strategy": name, "version": 1, "symbol": "EURUSD", "timeframe": "M5",
            "session": SESSION, "closures": [], "source": "broker-a", "quote_kind": "source", "eligible": True,
            "code_sha256": "b"*64, "sheet_sha256": "c"*64, "deps_sha256": SHA, "engine": "abc",
            "second_round": True, "current": None, "warmup_days": 1, "unit_mib": 400, **values}


def samples(host="ws", start=MIDNIGHT, end=NOW):
    rows = []
    for i, t in enumerate(range(start, end + 1, 60)):
        profile = {"id": "similar", "symbol": "EURUSD", "timeframe": "M5", "warmup_days": 1, "state": "running",
                   "cpu_pct": 4, "memory_mib": 160, "ledger_mib": 4, "deps_sha256": SHA}
        quote = {"symbol": "EURUSD", "kind": "source", "source": "broker-a", "gaps": 0,
                 "bar": iso(t-60), "at": iso(t)}
        rows.append({"at": t, "host": host, "checked_at": t, "last_contact": t, "last_merge": t,
                     "enabled": True, "accepting": True, "admitted": True, "linked": True, "quote_known": True,
                     "healthy": True, "merged": True, "alarm": False, "handoff": [], "roles": [], "ownership_ok": True,
                     "deps_sha256": SHA, "total_mib": 16384, "budget_mib": 8192, "floor_mib": 3072,
                     "free_mib": 8000, "commit_mib": 8000, "commit_floor_mib": 1024, "light": False, "cap": None,
                     "research_slots": 2, "research": [], "cpu_pct": 30,
                     "placement": {"ticks": [3000*i, 10000*i], "edge_at": iso(t), "lane_at": iso(t), "engine": "abc",
                     "maintenance": False, "autonomous": True, "publisher_ok": True, "chain_ok": True, "disk_ok": True,
                     "quotes": [quote], "pipelines": [profile],
                     "volumes": [{"id": "C", "roles": ["ledger", "live", "master", "outbox"],
                                  "total_mib": 100000, "free_mib": 80000-i}]}})
    return rows


def context(c=None, hosts=("ws",)):
    return {"candidates": [c or candidate()], "hosts": hosts, "pipelines": 1, "cap": 12,
            "registry_revision": "reg", "assignments_revision": "assigned"}


def evaluate(data, c=None, held=(), cfg=CFG, now=NOW):
    return p.preview(context(c, tuple(data)), data, held, now, cfg)[0]


def test_policy_is_proposed_and_execution_switch_precedes_any_disk_change(tmp_path):
    cfg = p.policy()
    assert (cfg["status"], cfg["execution_enabled"], cfg["sample_s"], cfg["fresh_s"], cfg["healthy_samples"]) == (
        "建議值，未裁定", False, 30, 90, 3)
    with pytest.raises(PermissionError):
        store.reserve(tmp_path / "runs", "a"*32, "p", "w", "x", "research")
    assert not (tmp_path / "runs").exists()


def test_rank_by_feed_history_then_control_outage_then_minimum_margin_count_and_station_id():
    hist = {h: samples(h) for h in ("b", "a", "c", "d", "e", "f")}
    # An opening-period quote gap older than the last healthy hour.
    hist["b"][5]["placement"]["quotes"][0]["gaps"] = 1
    hist["c"][8]["linked"] = False              # feed continued despite control outage
    hist["e"][-1]["free_mib"] = 3800
    hist["f"][-1]["roles"] = [{"pipeline": "one", "role": "formal", "cost_mib": 400}]
    result = evaluate(hist)
    assert result["ranked"] == ["a", "d", "f", "e", "c", "b"]
    assert result["recommended"] == "a" and result == evaluate(dict(reversed(list(hist.items()))))
    assert {s["host"]: s["gap_minutes"] for s in result["stations"]}["c"] == 0


@pytest.mark.parametrize(("fault", "reason"), [
    ("single", "席位"), ("stale", "過期"), ("volume", "磁碟預留不足"), ("symbol", "完整行情"),
    ("source", "完整行情"), ("version", "依賴"), ("cot", "外部資料"), ("handoff", "交接或管道歸屬"),
    ("merge", "併帳進度"), ("chain", "寄件"), ("cpu", "處理器用量"), ("no_cpu", "整機或同品種"),
    ("no_ram", "即時實體"), ("memory", "實體記憶體低於"), ("commit", "可提交記憶體低於"),
    ("closure", None),
])
def test_exclusions_fail_closed(fault, reason):
    c = candidate()
    hist = samples()
    s = hist[-1]
    evidence = s["placement"]
    q = evidence["quotes"][0]
    if fault == "single":
        s.update(light=True, roles=[{"pipeline": "parallel", "role": "parallel", "cost_mib": 400}])
    elif fault == "stale":
        s["checked_at"] -= 400
    elif fault == "volume":
        evidence["volumes"][0]["free_mib"] = 10240
    elif fault == "symbol":
        q["symbol"] = "GBPUSD"
    elif fault == "source":
        q["source"] = "broker-b"
    elif fault == "version":
        s["deps_sha256"] = "9"*64
    elif fault == "cot":
        c["external_required"] = True
    elif fault == "handoff":
        s["handoff"] = ["other"]
    elif fault == "merge":
        s["merged"] = False
    elif fault == "chain":
        evidence["chain_ok"] = False
    elif fault == "cpu":
        for x in hist[-10:]:
            x["cpu_pct"] = 67
    elif fault == "no_cpu":
        for x in hist:
            x["cpu_pct"] = None
            x["placement"]["resource_limits"] = {"cpu_percent": 20}
    elif fault == "no_ram":
        s["free_mib"] = None
    elif fault == "memory":
        s["free_mib"] = 3300
    elif fault == "commit":
        s["commit_mib"] = 1300
    elif fault == "closure":
        c["closures"] = [[iso(NOW-600), iso(NOW+3600)]]
        for x in hist[-10:]:
            x["placement"]["quotes"][0]["bar"] = iso(NOW-660)
    result = evaluate({"ws": hist}, c)
    if reason is None:
        assert result["recommended"] == "ws", result
    else:
        assert result["recommended"] is None
        assert reason in " ".join(result["stations"][0]["reasons"])


def test_two_stations_disconnected_pause_healthy_one_and_existing_retains_position():
    hist = {n: samples(n) for n in ("a", "b", "c")}
    for h in ("a", "b"):
        hist[h][-1]["linked"] = False
    result = evaluate(hist)
    assert result["recommended"] is None
    assert all("多個工作站同時失聯" in " ".join(s["reasons"]) for s in result["stations"])
    assert evaluate(hist, candidate(current="a"))["recommended"] == "a"
    for h in ("a", "b"):
        hist[h][-1]["linked"] = True
        hist[h][-2]["healthy"] = False
    assert evaluate(hist)["ranked"] == ["c"]


def test_office_example_and_new_probe_accounts_for_each_reservation_once():
    hist = samples()
    s = hist[-1]
    s.update(free_mib=3800, roles=[{"pipeline": f"p{i}", "role": "edge", "cost_mib": 400} for i in range(6)],
             research=[{"owner": "screen", "cost_mib": 1024, "reserved_at": NOW-100,
                        "available_bytes": {"physical": 7900*1024**2, "commit": 12000*1024**2}, "shadow": 6}
                       for _ in range(2)])
    held = {"pipeline": "p7", "role": "parallel", "state": "reserved", "expires_at": NOW+300,
            "host": "ws", "cost_mib": 400, "cpu_peak": 8, "volume_costs": {"C": 3}}
    st = evaluate({"ws": hist}, held=[held])["stations"][0]
    assert st["static_after_mib"] == 8192 - 5248 and st["physical_after_mib"] == 3000
    # New real copy is present in static occupancy and the physical reading. Do not debit it again.
    s["roles"].append({"pipeline": "p7", "role": "parallel", "cost_mib": 400})
    s["free_mib"] = 3400
    st = evaluate({"ws": hist}, held=[held])["stations"][0]
    assert st["static_after_mib"] == 8192 - 5248 and st["physical_after_mib"] == 3000


def test_persistence_pure_preview_concurrent_last_slot_retry_and_expiry(tmp_path):
    cfg = {**CFG, "execution_enabled": True}
    ctx = context()
    ctx["candidates"].append(candidate("beta"))
    history = samples()
    store.record(tmp_path, ctx, history, NOW, cfg)
    view = store.view(tmp_path, NOW, cfg)
    assert view["pipelines"][0]["recommended"] == "ws", view
    assert view == store.view(tmp_path, NOW, cfg)
    def attempt(kv):
        name, rid = kv
        try:
            return store.reserve(tmp_path, rid, name, "ws", view["version"], "tester", now=NOW, cfg=cfg)
        except ValueError:
            return None
    with ThreadPoolExecutor(2) as pool:
        wins = [w for w in pool.map(attempt, [("alpha", "a"*32), ("beta", "b"*32)]) if w]
    assert len(wins) == 1
    win = wins[0]
    assert attempt((win["pipeline"], win["id"])) == win
    assert win["registry_revision"] == "reg" and win["assignments_revision"] == "assigned"
    assert store.view(tmp_path, NOW, cfg)["stations"][0]["reserved_mib"] == 400
    assert p.active_holds([win], NOW+301) == []
    assert p.active_holds([{**win, "state": "unconfirmed"}], NOW+5000)
    expired = store.view(tmp_path, NOW+5000, cfg)
    assert expired["stations"][0]["stale"] and all(not c["recommended"] for c in expired["pipelines"])


def test_preview_http_get_reads_only_no_missing_path_created(tmp_path):
    from fx.web.server import Handler, TOKEN_HEADER
    request = Handler.__new__(Handler)
    request.server = SimpleNamespace(app=SimpleNamespace(runs_dir=tmp_path/"not-created"), token="fixture-token")
    request.headers = {"Host": "127.0.0.1"}
    request.path = "/api/diag/shadow-placement"
    replies = []
    request._json = lambda code, result: replies.append((code, result))
    request._dispatch("GET")
    assert replies.pop()[0] == 403
    request.headers[TOKEN_HEADER] = request.server.token
    request._dispatch("POST")
    assert replies.pop()[0] == 405
    request._dispatch("GET")
    status, out = replies.pop()
    assert status == 200 and out["preview_only"] and not request.server.app.runs_dir.exists()


def test_worker_probe_exposes_only_public_report_fields_and_sampler_uses_real_volumes(tmp_path, monkeypatch):
    from fx.edge import shadow_resources as resources
    from fx.edge.settings import EdgeConfig
    from fx.edge.outbox import atomic_write_json
    cfg = EdgeConfig(tmp_path / "station", shadow_enabled=True)
    monkeypatch.setattr(EdgeConfig, "from_settings", lambda *a: cfg)
    monkeypatch.setattr("fx.edge.settings.merged_settings", lambda **k: {})
    monkeypatch.setattr(resources, "cpu_ticks", lambda: [30, 100])
    atomic_write_json(cfg.status_file, {"now": iso(NOW), "code_sha": "abc", "disk_free_mib": 25000,
          "shadow": {"lane": {"now": iso(NOW)}, "publisher": {"last_run_at": iso(NOW)}, "outbox_chain_ok": True},
          "sources": [{"source": "sim", "private": "not-public", "symbols": [{"symbol": "EURUSD",
                      "last_bar": iso(NOW-60), "gaps_open": 0}]}], "private": "not-public"})
    obs = resources.observation()
    assert obs["ticks"] == [30, 100] and obs["chain_ok"]
    assert sum("ledger" in v["roles"] for v in obs["volumes"]) == 1
    assert "not-public" not in json.dumps(obs) and str(tmp_path) not in json.dumps(obs)
    # Produce the real sampler's merged signal from synthetic pull and applier watermarks.
    host_dir = tmp_path / "pull"
    atomic_write_json(host_dir / "ws/pull_status.json", {"last_contact": iso(NOW), "state": "connected",
                    "cursor_seq": 11, "remote_last_seq": 11})
    row = {"id": "ws", "enabled": True, "state": "ready", "client": {"accepting": True},
           "admission": {"ok": True, "physical_available_bytes": 5000*1024**2}, "placement": obs,
           "total_physical_bytes": 12000*1024**2, "last_checked": iso(NOW)}
    result = sampler.sample(row, {}, sampler.pool_settings({}), [], [], True, [], host_dir, NOW, CFG)
    assert result["healthy"] and result["free_mib"] == 5000
    assert not sampler.sample(row, {}, sampler.pool_settings({}), [], [], True, [], host_dir, NOW+200, CFG)["linked"]


def test_real_shadow_page_shows_load_and_rank_in_two_sizes_without_writes(tmp_path):
    import os
    from pathlib import Path
    from urllib.parse import urlsplit
    browser_api = pytest.importorskip("playwright.sync_api")
    static = Path(__file__).parents[1] / "src/fx/web/static"
    store.record(tmp_path, context(), samples(), NOW, CFG)
    view = store.view(tmp_path, NOW, CFG)
    writes, errors = [], []
    with browser_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(executable_path=os.environ.get("M5_CHROMIUM_EXECUTABLE"))
        except browser_api.Error as exc:
            pytest.skip(f"無法啟動 Chromium：{exc}")
        for width in (400, 1280):
            page = browser.new_page(viewport={"width": width, "height": 900})
            page.on("pageerror", lambda error: errors.append(str(error)))
            def serve(route):
                path = urlsplit(route.request.url).path
                if route.request.method != "GET":
                    writes.append(path)
                if path == "/":
                    return route.fulfill(path=static/"index.html", content_type="text/html")
                if path.startswith("/static/"):
                    f = static / path.removeprefix("/static/")
                    return route.fulfill(path=f) if f.is_file() else route.fulfill(status=404)
                reads = {"/api/shadow": [], "/api/diag/shadow-placement": view,
                         "/api/shadow/_auto": {"total": {"count": 0, "cap": 12}},
                         "/api/projection/shadow": {"panels": {}}, "/api/diag/shadow-overlap": {"available": []}}
                return route.fulfill(json=reads.get(path, {}))
            page.route("**/*", serve)
            page.goto("http://shadow-synthetic.test/#/shadow")
            panel = page.get_by_role("region", name="工作站負載與影子分派預覽")
            panel.get_by_text("管道建議與排除原因").wait_for()
            panel.locator("summary").filter(has_text="建議 ws").click()
            assert "同型管道可再容納" in panel.inner_text() and "最小餘量" in panel.inner_text()
            assert panel.get_by_role("button").count() == 0
            assert panel.bounding_box()["width"] <= width
            page.close()
        browser.close()
    assert not writes and not errors


def test_maintenance_or_incomplete_inputs_keep_last_owner_and_readings(tmp_path):
    hist = samples()
    ctx = context(candidate(current="ws"))
    store.record(tmp_path, ctx, hist, NOW, CFG)
    late = {**hist[-1], "at": NOW+60, "checked_at": NOW+60, "linked": False,
            "healthy": False, "quote_known": False, "placement": {}, "free_mib": None}
    store.record(tmp_path, ctx, [late], NOW+60, CFG)
    view = store.view(tmp_path, NOW+60, CFG)
    assert view["stations"][0]["measured_at"] == NOW and view["stations"][0]["available_mib"] == 8000
    assert view["stations"][0]["stale"] and view["pipelines"][0]["recommended"] == "ws"


def test_manual_seed_side_effect_holds_past_expiry_until_verified(tmp_path):
    cfg = {**CFG, "execution_enabled": True}
    ctx = context()
    store.record(tmp_path, ctx, samples(), NOW, cfg)
    version = store.view(tmp_path, NOW, cfg)["version"]
    r = store.reserve(tmp_path, "7"*32, "alpha", "ws", version, "operator", now=NOW, cfg=cfg)
    op = {"id": "3"*32, "pipeline": "alpha", "host": "ws", "phase": "parallel", "kind": "seed",
          "started_at": iso(NOW+1), "step": "arming"}
    store.record(tmp_path, {**ctx, "operations": [op]}, [], NOW+2, cfg)
    # A later report still has the reservation after both the original TTL and a console restart.
    store.record(tmp_path, {**ctx, "operations": [op]}, [], NOW+301, cfg)
    station = store.view(tmp_path, NOW+301, cfg)["stations"][0]
    assert station["reservations"][0]["state"] == "unconfirmed" and station["reserved_mib"] == r["cost_mib"]
    store.record(tmp_path, {**ctx, "operations": [{**op, "step": "aborted"}]}, [], NOW+302, cfg)
    assert store.view(tmp_path, NOW+302, cfg)["stations"][0]["reservations"] == []
