"""2026-11-22 代碼審計修正的回歸測試（每條在改前代碼上須失敗）。"""
from types import SimpleNamespace


# ── A5：停機排空須計入回測任務（公開欄位是 status）──────────
def test_a5_drain_counts_queued_and_running_backtests():
    from fx.web.server import _active_managed_work

    class Screen:
        def listing(self):
            return {"jobs": []}

    class Jobs:
        def list(self):
            return [{"id": "aaaaaaaa", "status": "queued"}, {"id": "bbbbbbbb", "status": "running"},
                    {"id": "cccccccc", "status": "done"}]

    class Stub:
        screen_jobs, jobs, gen, optimizer = Screen(), Jobs(), None, None

    rows = [r for r in _active_managed_work(Stub()) if r["kind"] == "backtest"]
    assert {(r["id"], r["state"]) for r in rows} == {("aaaaaaaa", "queued"), ("bbbbbbbb", "running")}


# ── A9：--gap-minutes 0 是有效值，不得被默認值頂掉 ──────────
def _run_quality(monkeypatch, gap_arg):
    from fx import cli
    seen = []
    monkeypatch.setattr(cli, "_symbols", lambda args: {})
    monkeypatch.setattr(cli.quality, "build", lambda d, s, gap: seen.append(gap) or {})
    monkeypatch.setattr(cli.quality, "derived_summary", lambda *a: {})
    monkeypatch.setattr(cli.quality, "write", lambda rep, d: ("a.md", "a.json"))
    monkeypatch.setattr(cli.config, "settings", lambda: {"quality": {"gap_minutes": 5}})
    monkeypatch.setattr(cli.config, "data_dir", lambda: "d")
    monkeypatch.setattr(cli.config, "reports_dir", lambda: "r")
    cli.cmd_quality_report(SimpleNamespace(gap_minutes=gap_arg))
    return seen


def test_a9_gap_minutes_zero_is_kept(monkeypatch):
    assert _run_quality(monkeypatch, 0) == [0]


def test_a9_gap_minutes_none_uses_default(monkeypatch):
    assert _run_quality(monkeypatch, None) == [5]


# ── A1：COT 第二輪預檢的上限時刻須在 8 份 moving reports 抓完之後才取 ──
def test_a1_cot_preflight_upper_bound_taken_after_moving_reports(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    import pytest
    from fx.data.cot_context import CotContextError, _canonical_hash
    from fx.data import cot_index
    from fx.inbox import cot_eligibility
    from fx.screen import v2_second_round
    from fx.strategies import loader
    from tests.test_screen_v2_second_round import _registered, _rules

    clock = {"t": datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)}

    def tick():  # 每次取時刻都前進一秒：模擬真實抓取耗時
        clock["t"] += timedelta(seconds=1)
        return clock["t"]

    monkeypatch.setattr(v2_second_round, "_utc_now", tick)
    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    db = _registered(ledger_path)
    binding = {"cot_live_feed_id": "a" * 64,
               "requirements": [{"id": "eur", "contract_code": "099741", "report_type": "legacy",
                   "category": "noncommercial", "series": "futures_only", "fields": ["net"]}]}
    qualification = {"symbol": "EURUSD", "family_id": "alpha", "version_id": "alpha_i01:v1",
                     "strategy_code": "alpha_i01", "strategy_version": 1,
                     "first_round_floor_pips": 0.1, "shadow": {}, "cot_binding": binding}
    fake_store = type("S", (), {"_view": type("V", (), {"_report_date_index": {}})()})()
    monkeypatch.setattr(cot_eligibility, "verify_binding", lambda *_a: True)
    monkeypatch.setattr(cot_eligibility, "verify_source_binding", lambda *_a: True)
    monkeypatch.setattr(loader, "open_second_round_cot_store", lambda *_a, **_k: fake_store)
    monkeypatch.setattr(loader, "load_class", lambda *_a, **_k: object)
    html_path, receipt_path = tmp_path / "index.htm", tmp_path / "receipt.json"
    html_path.write_text("fixture index")
    receipt_path.write_text("fixture receipt")
    monkeypatch.setattr(cot_index, "capture_current_index", lambda *_a, **_k: {
        "html_path": str(html_path), "receipt_path": str(receipt_path)})
    monkeypatch.setattr(cot_index, "verify_current_index_proof", lambda *_a, **k: {
        "schema": "fx-cot-index-proof-v1", "index_sha256": "a" * 64, "receipt_sha256": "b" * 64,
        "report_dates": ["2026-11-10"],
        "retrieved_at_utc": k["not_before_utc"].isoformat().replace("+00:00", "Z")})
    pages = [{"report_type": rt, "series": se, "official_family": fa, "report_date": "2026-11-10",
              "report_sha256": "c" * 64, "receipt_sha256": "d" * 64, "records": []}
             for rt, se, fa in (("legacy", "futures_only", "cme"), ("legacy", "futures_only", "comex"),
                 ("legacy", "combined", "cme"), ("legacy", "combined", "comex"),
                 ("tff", "futures_only", "financial"), ("tff", "combined", "financial"),
                 ("disaggregated", "futures_only", "other"), ("disaggregated", "combined", "other"))]
    moving = {"schema": "fx-cot-moving-reports-proof-v1", "reports": pages}
    moving["proof_sha256"] = _canonical_hash(moving)

    def capture_reports(*_a, **_k):  # 真實回執的抓取時刻＝抓的那一刻
        return {**moving, "_retrieved": tick()}

    def verify_reports(proof, _root, not_before_utc, not_after_utc):  # 與真實校驗同一條規則
        if not not_before_utc <= proof["_retrieved"] <= not_after_utc:
            raise ValueError("CFTC moving-report receipt is outside the reservation preflight window")
        return moving

    monkeypatch.setattr(cot_index, "capture_current_reports", capture_reports)
    monkeypatch.setattr(cot_index, "verify_current_reports_proof", verify_reports)
    # 通過新鮮度預檢後才會走到覆蓋檢查（假 store 無報期日曆 ⟹ 這個錯誤）
    with pytest.raises(CotContextError, match="缺少官方報期日曆"):
        v2_second_round._execute_family("alpha", "EURUSD", settings={"screen_v2": {
            "second_round_cot_extension_manifest_sha256":
                "d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2"}},
            rules=_rules(True), ledger=db, ledger_path=ledger_path, audit_path=audit_path,
            qualification_provider=lambda *_a, **_k: qualification,
            holdout_provider=lambda *_a, **_k: pytest.fail("must not run"),
            now=datetime(2026, 11, 19, tzinfo=timezone.utc))


# ── A3：亂序/重複的時差觀測不得產生重疊段或讓 current 倒退 ──────
def test_a3_late_conflicting_observations_inside_segment_are_ignored():
    from fx.bridge import timeconv
    h = timeconv.OffsetHistory()
    for at in range(1000, 1541, 60):
        h.observe(7200, at)                       # 舊段 [1000, 1540]
    assert h.segments == [{"off": 7200, "from": 1000, "to": 1540}]
    for at in (1200, 1260, 1320):                 # 遲到、落在段內、時差不同
        assert h.observe(10800, at) is None
    assert len(h.segments) == 1 and h.current == 7200


def test_a3_repeated_timestamp_counts_once():
    from fx.bridge import timeconv
    h = timeconv.OffsetHistory()
    h.observe(7200, 1000)
    for _ in range(timeconv.CONFIRM_N + 2):
        assert h.observe(10800, 2000) is None     # 同一時刻重複，不得確認換時差
    assert h.current == 7200
    assert h.observe(10800, 2060) is None
    assert h.observe(10800, 2120) == "changed"    # 三個不同遞增時刻才確認
    segs = h.segments
    assert segs[-1]["from"] > segs[-2]["to"]


# ── A2：保留段回測的 run 只授權同品種的保留段行情 ──────────────
def test_a2_holdout_run_does_not_authorize_other_symbol(tmp_path):
    import pandas as pd
    import pytest
    from conftest import random_walk_m1
    from fx.backtest import CostModel, HoldoutPass, Sizing, run_backtest
    from fx.backtest.ledger import write_run
    from fx.data import config, derived, store
    from fx.strategies import REGISTRY
    from fx.strategies.ma_cross import MACross
    from fx.web import api
    from fx.web.api import ApiError, App

    segments = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
                "holdout": ["2024-01-01", None]}
    data_dir, runs_dir = tmp_path / "data", tmp_path / "runs"
    for sym, seed in (("EURUSD", 3), ("XAUUSD", 4)):
        store.merge_write(data_dir, sym, random_walk_m1(start="2023-12-11", days=28, seed=seed))
        derived.build(data_dir, sym, log=lambda *a: None)
    m1 = store.read_m1(data_dir, "EURUSD")
    run_id = "20240201-000000_ma_cross_EURUSD_M15"
    res = run_backtest(m1[m1["time"] < pd.Timestamp("2024-01-06", tz="UTC")], MACross(fast=3, slow=8),
                       symbol="EURUSD", spec=config.symbol("EURUSD"), timeframe="M15",
                       start="2024-01-02", end="2024-01-06", cost=CostModel("data"),
                       sizing=Sizing("fixed", lots=0.1), segments=segments,
                       holdout=HoldoutPass("ma_cross", log_path=tmp_path / "holdout.log"))
    write_run(runs_dir / run_id, res, {"run_id": run_id, "segment": None, "holdout": True})
    app = App(runs_dir=runs_dir, data_dir=data_dir, segments=segments, symbols=config.symbols(),
              registry=REGISTRY)
    cut = int(pd.Timestamp("2024-01-01", tz="UTC").timestamp())
    q = {"tf": "M15", "from": cut, "to": cut + 8 * 86400, "run": run_id, "limit": 20000}
    _, own = api.bars(app, {**q, "symbol": "EURUSD"})
    assert any(ct > cut for ct in own["ct"])                 # 同品種：區間內照常授權
    with pytest.raises(ApiError) as e:                       # 他品種：等同沒給 run
        api.bars(app, {**q, "symbol": "XAUUSD"})
    assert e.value.status == 403
    _, h1 = api.bars(app, {**q, "tf": "H1", "symbol": "EURUSD"})   # 同品種換週期不增加資訊，允許
    assert any(ct > cut for ct in h1["ct"])


# ── A7：時間閘門接受的「只有日期」行，取觀測值時不得再被拒 ──────────
def _bare_cot_store(policy):
    from fx.data.cot import CotStore
    store = object.__new__(CotStore)
    store.release_time_policy = policy
    store._report_date_index = {}
    store.verify_sources = False
    store.manifest_sha256 = "m" * 64
    return store


def _footer_row():
    return {"report_date": "2019-01-08", "release_precision": "official_footer_date",
            "updated_local_date": "2019-01-11",
            "categories": {"noncommercial": {"long": 100.0, "short": 40.0}}}


def test_a7_footer_date_row_selected_by_gate_yields_observation():
    store = _bare_cot_store("ny_next_session_open_v1")
    row = _footer_row()
    gate = store._time_gate(row)
    assert gate is not None                                   # 閘門接受（週五發布 ⟹ 週日 17:00 紐約）
    obs = store._observation(row, "099741", "legacy", "noncommercial", "futures_only", gate[0], {})
    assert obs.net == 60.0 and obs.release_precision == "official_footer_date"
    assert obs.estimated_session_open_utc == row["_release_time_estimated_open_utc"]


def test_a7_without_policy_date_only_row_still_unavailable():
    import pytest
    from fx.data.cot import CotUnavailable
    store = _bare_cot_store(None)
    with pytest.raises(CotUnavailable, match="unknown release time"):
        store._observation(_footer_row(), "099741", "legacy", "noncommercial", "futures_only", None, {})


# ── A4：被拒收的行情包不得讓來源仍顯示就緒 ──────────────────
def test_a4_rejected_bar_packets_tracked_and_reset(tmp_path):
    from tests.test_bridge_receiver import BridgeConfig, Clock, Receiver, SYMS, OFF, bar, bars_pkt, post, ts
    a = ts("2026-03-04 10:00")
    rec = Receiver(BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, history_check=False), SYMS,
                   tmp_path / "live", tmp_path / "state.json", now=Clock(a))
    for _ in range(3):                               # 未來根 ⟹ 整包拒收
        st, _out = post(rec, "bars", bars_pkt([bar(a - 120), bar(a + 3600)], a))
        assert st == 400
    src = rec.state["sources"]["broker-demo01"]
    assert src["bars_reject_streak"] == 3 and "未來" in src["last_bars_reject"]["reason"]
    assert src.get("last_accepted_bars") is None
    st, _out = post(rec, "bars", bars_pkt([bar(a - 120)], a))
    assert st == 200
    assert src["bars_reject_streak"] == 0 and src["last_accepted_bars"]


def test_a4_relay_not_ready_while_bars_keep_being_rejected():
    import time
    from datetime import datetime, timezone
    from fx.operations.manager_snapshot import _enrich_relay
    now = time.time()
    seen = datetime.fromtimestamp(now - 2, timezone.utc).isoformat()
    base = {"last_heartbeat": seen, "connected": True, "server": "FXCM-USDReal03"}
    row = {"pid": 1, "state": "running"}
    _enrich_relay(row, {**base, "bars_reject_streak": 3, "last_bars_reject": {"reason": "未來根"}},
                  "windows-office", "FXCM-USDReal03", now, 30)
    assert row["state"] == "degraded" and "拒收" in row["detail"]
    row = {"pid": 1, "state": "running"}
    _enrich_relay(row, {**base, "bars_reject_streak": 1}, "windows-office", "FXCM-USDReal03", now, 30)
    assert row["state"] == "ready"


def test_a4_status_view_warns_on_reject_streak(tmp_path):
    import json, time
    from datetime import datetime, timezone
    from fx.bridge import status
    from tests.test_bridge_receiver import SYMS
    now = time.time()
    st = {"running": True, "config": {"stale_after_s": 30}, "updated_at": datetime.now(timezone.utc).isoformat(),
          "sources": {"broker-demo01": {"server": "Broker-Demo01", "connected": True,
              "last_seen": datetime.fromtimestamp(now - 1, timezone.utc).isoformat(), "symbols": {},
              "bars_reject_streak": 4, "last_bars_reject": {"reason": "未來根"}}}}
    p = tmp_path / "state.json"
    p.write_text(json.dumps(st), encoding="utf-8")
    view = status.load_view(p, SYMS, now=now)
    texts = json.dumps(view, ensure_ascii=False)
    assert "行情包連續被拒收 4 次" in texts


# ── A8：年度缺口網格覆蓋整年，年初/年末缺失要算進去 ──────────────
def test_a8_year_grid_counts_leading_and_trailing_gaps():
    import pandas as pd
    from fx.data import config, quality
    session = config.symbol("EURUSD")["session"]
    full = pd.date_range("2020-01-03", "2020-12-29 23:59", freq="1min", tz="UTC")
    t = pd.Series(full[quality.open_mask(full, session)])   # 中間連續（只有開市分鐘），缺 1/1–1/2 與 12/30–12/31
    start, end = quality.year_grid(t, 2020, [2019, 2020, 2021])
    assert start == pd.Timestamp("2020-01-01", tz="UTC")
    assert end == pd.Timestamp("2020-12-31 23:59", tz="UTC")
    old_gaps, _ = quality.count_gaps(t, session, 60)
    new_gaps, _ = quality.count_gaps(t, session, 60, start=start, end=end)
    assert old_gaps == 0 and new_gaps == 2            # 年初、年末
    # 首年從數據起點、末年到數據終點，不虛構數據之外的缺口
    s0, _ = quality.year_grid(t, 2020, [2020, 2021])
    _, e1 = quality.year_grid(t, 2020, [2019, 2020])
    assert s0 == t.min() and e1 == t.max()


# ── 控制台 P0-4：暫停原因三處同源 ───────────────────────────
def test_p0_4_pause_summary_from_receipt():
    from datetime import datetime, timezone
    from fx.shadow.pause_status import summarize
    receipt = {"inspection_state": "waiting", "pending_reasons": [
        "等待 Real03 點差樣本：EURUSD 缺 Tue/06,Tue/07；XAUUSD 缺 Wed/04",
        "fxcm-eur-ma：暖機區間與未完成點差樣本重疊"]}
    out = summarize(receipt, now=datetime(2026, 11, 22, 3, 0, tzinfo=timezone.utc))   # 週日
    assert out["summary"] == "等待點差樣本（EURUSD 缺 2 個時段、XAUUSD 缺 1 個時段）"
    assert out["estimate_utc"] == "2026-11-25T05:00:00Z"                              # 週三 04:00 桶結束
    assert out["by_pipeline"] == {"fxcm-eur-ma": "暖機區間與未完成點差樣本重疊"}
    assert summarize({"inspection_state": "complete", "pending_reasons": []})["summary"] is None


def test_p0_4_manager_detail_uses_same_summary(monkeypatch, tmp_path):
    import json
    from fx.operations import manager_snapshot
    from fx.shadow import pass_receipt
    from fx.shadow.pause_status import summarize
    receipt = {"inspection_state": "waiting", "pending_reasons": [
        "等待 Real03 點差樣本：EURUSD 缺 Tue/06", "fxcm-eur-ma：暖機區間與未完成點差樣本重疊"]}
    path = tmp_path / ".cache" / "service-manager" / "services" / "shadow-work.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(receipt), encoding="utf-8")
    monkeypatch.setattr(pass_receipt, "validated_receipt", lambda raw, _root: raw)
    monkeypatch.setattr(manager_snapshot, "system_settings", lambda: {"bridge": {}})
    rows = [{"id": "shadow", "state": "ready", "detail": "進程存活"}]
    manager_snapshot._attach_success_receipts(tmp_path, rows, {})
    want = summarize(receipt)["summary"]
    assert rows[0]["pause_summary"] == want and rows[0]["detail"] == "進程存活；" + want


# ── 控制台 P0-5：系統頁顯示生效中的兩輪制數值，與配置逐項一致 ─────────
def test_p0_5_screen_rules_view_matches_config():
    import yaml
    from fx.screen.v2_rules import DEFAULT_CONFIG
    from fx.web.console import screen_rules_view
    cfg = yaml.safe_load(open(DEFAULT_CONFIG, encoding="utf-8"))
    view = screen_rules_view()
    items = dict(view["items"])
    assert view["active"] is cfg["enabled"] and view["ruleset_id"] == cfg["ruleset_id"]
    assert items["A 類首輪筆數至少"] == str(cfg["A"]["minimum_trades"])
    assert f"{cfg['A']['A3']['positive_years_fraction_min'] * 100:g}%" in items["A3 年度與集中度"]
    assert f"> {cfg['A']['A4']['threshold']}" in items["A4 相關性去重"]
    b = cfg["B"]["minimum_trades_by_interval"]
    assert items["B 類筆數至少"] == f"調參段 {b['tune_minimum']} 筆、驗證段 {b['validate_minimum']} 筆"
    assert "data_spread" not in items["A2 成本壓力"] and "IID" not in items["A1 期望值單側下界"]


# ── 控制台 P0-1：主圖改累計點數；1% 風險示意曲線不會變負 ───────────────
def test_p0_1_aggregate_reports_pips_and_risk_sim():
    from fx.screen.chart_history import _aggregate
    period = {"start": "2023-12-01T00:00:00Z", "end_exclusive": "2024-01-01T00:00:00Z"}
    # 固定 1 手連虧：美元曲線會跌破零，點數與 1% 示意曲線不會
    trades = [{"entry_time": f"2023-12-{d:02d}T00:00:00Z", "exit_time": f"2023-12-{d:02d}T01:00:00Z",
               "direction": "long", "lots": 1, "entry_price": 1.1000, "initial_stop": 1.0950,
               "pnl_pips": -50.0, "pnl_usd": -5000.0} for d in range(1, 4)]
    data = _aggregate(trades, 10000.0, period, pip_size=0.0001)
    assert data["summary"]["final_balance"] == -5000.0             # 舊美元口徑確實會變負
    assert data["summary"]["total_pips"] == -150.0 and data["summary"]["max_drawdown_pips"] == 150.0
    assert [p["cum_pips"] for p in data["pips"]] == [0.0, -50.0, -100.0, -150.0]
    sim = data["risk_sim"]
    assert len(sim["points"]) == 4 and abs(sim["final"] - 10000 * 0.99 ** 3) < 1e-6 and sim["final"] > 0
    assert [m["pnl_pips"] for m in data["monthly"]] == [-150.0]


def test_p0_1_risk_sim_unavailable_without_stop():
    from fx.screen.chart_history import _aggregate
    period = {"start": "2023-12-01T00:00:00Z", "end_exclusive": "2024-01-01T00:00:00Z"}
    trades = [{"entry_time": "2023-12-01T00:00:00Z", "exit_time": "2023-12-01T01:00:00Z",
               "direction": "long", "lots": 1, "pnl_pips": 5.0, "pnl_usd": 50.0}]
    data = _aggregate(trades, 10000.0, period, pip_size=0.0001)
    assert data["risk_sim"]["points"] == [] and "初始止損" in data["risk_sim"]["unavailable_reason"]  # 精簡逐筆沒有這兩欄
    assert data["summary"]["total_pips"] == 5.0


# ── 控制台 P0-6：篩選派不出去時要說清楚是記憶體還是影子 ─────────────────
def test_p0_6_blocked_reason_distinguishes_memory_from_shadow():
    from tests.test_compute_pool import _live_cfg, _mt4, _pool, _row
    # 只有 1 條影子、預算夠，但即時可用記憶體扣底線後放不下 ⟹ memory（舊版顯示「影子運行占滿」）
    pool, state = _pool(cfg=_live_cfg(), rows=[_mt4(free=2000 * 1024 ** 2)], ids=["p1"], assignments={"p1": "mt4"})
    assert not pool.can_start("mt4", "screen")
    why = pool.blocked_reason("mt4", "screen")
    assert why["reason"] == "memory" and why["shadow_count"] == 1
    # 影子條數把預算佔滿 ⟹ shadow
    pool, state = _pool(rows=[_row("win")], ids=["p1", "p2", "p3"],
                        assignments={"p1": "win", "p2": "win", "p3": "win"})
    assert not pool.can_start("win", "screen") and pool.blocked_reason("win", "screen")["reason"] == "shadow"
    state["ids"].remove("p3")
    assert pool.can_start("win", "screen") and pool.blocked_reason("win", "screen") is None


# ── 控制台 P0-3：一鍵拉取補歷史庫；合成週期只原子覆寫受影響年份 ─────────
def test_p0_3_derived_since_year_keeps_older_files_and_replaces_atomically(tmp_path):
    from conftest import random_walk_m1
    from fx.data import derived, store
    m1 = random_walk_m1(start="2023-12-25", days=14, seed=5)
    store.merge_write(tmp_path, "EURUSD", m1)
    derived.build(tmp_path, "EURUSD", timeframes=("H1",), log=lambda *a: None)
    d = tmp_path / "derived" / "H1" / "EURUSD"
    old_2023 = (d / "2023.parquet").stat().st_mtime_ns
    (d / "keep-me.txt").write_text("x")                       # since_year 不刪目錄
    derived.build(tmp_path, "EURUSD", timeframes=("H1",), log=lambda *a: None, since_year=2024)
    assert (d / "2023.parquet").stat().st_mtime_ns == old_2023 and (d / "keep-me.txt").exists()
    assert (d / "2024.parquet").exists() and not list(d.glob(".*tmp-*"))


def test_p0_3_oanda_history_step_fetches_then_rebuilds(monkeypatch, tmp_path):
    import pandas as pd
    from fx.data import config, derived, oanda
    from fx.operations import cot_pull
    calls = []
    monkeypatch.setattr(config, "settings", lambda: {"oanda": {"base_url": "x", "start": "2024-01-01"}})
    monkeypatch.setattr(config, "oanda_key", lambda: "k")
    monkeypatch.setattr(config, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "symbols", lambda: {"EURUSD": {}, "XAUUSD": {}})
    monkeypatch.setattr(oanda, "Client", lambda *a, **k: object())
    monkeypatch.setattr(oanda, "last_oanda_time", lambda d, s: pd.Timestamp("2026-11-11", tz="UTC"))
    monkeypatch.setattr(oanda, "fetch_symbol", lambda c, s, *a, **k:
                        {"rows_written": 10 if s == "EURUSD" else 0, "last": "2026-11-21"})
    monkeypatch.setattr(derived, "build", lambda d, s, **k: calls.append((s, k.get("since_year"))))
    out = cot_pull._oanda_history_step(tmp_path)
    assert out["state"] == "completed" and calls == [("EURUSD", 2026)]   # 沒新數據的品種不重算
    assert "oanda_history" in cot_pull.STEPS


# ── 控制台 P0-7：COT 被擋的原因可行動；當時因缺 COT 跳過的任務標出可重新生成 ──
def test_p0_7_cot_block_reason_names_unconnected_markets():
    from fx.inbox.service import Inbox
    base = {"blocked": True, "label": "需外部數據（COT），暫不可生成", "eligibility_status": "blocked_unverified"}
    out = Inbox._explain_cot_block(base, {"market_candidates": ["JPY", "EUR"]})
    assert out["label"] == "需外部數據（COT：日圓 尚未接入）" and out["blocked"] is True
    assert out["cot_missing_markets"] == ["JPY"]
    assert Inbox._explain_cot_block(base, {"market_candidates": ["EUR"]})["cot_block_kind"] == "fields_unverified"
    assert Inbox._explain_cot_block(base, {"market_candidates": []})["cot_block_kind"] == "market_unspecified"
    assert Inbox._explain_cot_block(base, None) is base


def test_p0_7_skipped_for_cot_flagged_when_idea_now_verified(monkeypatch):
    from fx.genflow.flow import Flow
    from fx.inbox import cot_eligibility
    monkeypatch.setattr(cot_eligibility, "load_manifest",
                        lambda *a, **k: {"entries": {"K:I01": {"status": "verified"}, "K:I02": {"status": "blocked_unverified"}}})
    st = {"state": "skipped", "state_note": "引擎做不到，已跳過：引擎無法取得 CFTC COT", "origin": {"key": "K:I01"}}
    assert Flow._cot_now_available(st) is True
    assert Flow._cot_now_available({**st, "origin": {"key": "K:I02"}}) is False
    assert Flow._cot_now_available({**st, "state_note": "需要成交量"}) is False
    assert Flow._cot_now_available({**st, "state": "frozen"}) is False


# ── 菜單欄審查：休市不報注意、SSH 錯誤翻成中文、cot-poll 不吃同步錯 ─────────────
def test_menu_relay_stale_during_closed_market_is_waiting(monkeypatch):
    import time
    from datetime import datetime, timezone
    from fx.operations import manager_snapshot as ms
    now = time.time()
    src = {"last_heartbeat": datetime.fromtimestamp(now - 3600, timezone.utc).isoformat(), "connected": True}
    monkeypatch.setattr(ms, "_all_markets_closed", lambda _n: True)
    row = {"pid": 1, "state": "running"}
    ms._enrich_relay(row, src, "windows-mt4", "FXCM-USDDemo02", now, 30)
    assert row["state"] == "waiting" and "休市" in row["detail"] and row["error_summary"] is None
    monkeypatch.setattr(ms, "_all_markets_closed", lambda _n: False)
    row = {"pid": 1, "state": "running"}
    ms._enrich_relay(row, src, "windows-mt4", "FXCM-USDDemo02", now, 30)
    assert row["state"] == "stale"


def test_menu_ssh_errors_are_translated():
    from fx.operations.manager_snapshot import _operator_error
    msg = "RuntimeError: remote COT sync command returned 255: ssh: connect to host 100.83.90.53 port 22: Operation timed out"
    assert _operator_error(msg, "error", "家裡持倉同步") == "家裡持倉同步失敗：連不上 家裡工作站（100.83.90.53）（SSH 逾時）"
    assert _operator_error("weird failure", "error", "家裡持倉同步") == "家裡持倉同步執行失敗，請檢查狀態回執"


def test_menu_dependency_summary_used_in_digest(tmp_path):
    from fx.operations import manager_snapshot
    raw = {"services": [], "cot_report": {"poll": {"state": "success"}, "sync": {"state": "success"}},
           "batches": {"batches": []}, "pull": {"state": "idle"},
           "dependencies": [{"id": "tailscale", "state": "unavailable",
                             "summary": "本機 Tailscale 未連線（家裡、辦公室都連不上），請打開 Tailscale 連線"}]}
    digest = manager_snapshot.present_snapshot(raw, root=tmp_path)["manager_digest"]
    assert "本機 Tailscale 未連線" in (digest["detail"] or "")
    assert "外部連線依賴暫時不可用" not in (digest["detail"] or "")


# ── 控制台 P1-1：總覽提醒去重 ─────────────────────────────────
def test_p1_1_dedupe_attention():
    from fx.web.console import dedupe_attention
    a = {"level": "info", "text": "XAUUSD 的小數位數與設置不一致", "detail": "EA 報 2 位", "href": "#/live"}
    b = {"level": "info", "text": "休市期間的 EA 心跳逾時：Demo02", "detail": "x", "href": "#/live"}
    assert dedupe_attention([a, b, dict(a)]) == [a, b]


# ── 控制台 P1-3：篩選列表一句話原因 ──────────────────────────────
def test_p1_3_stop_reason_from_record_values():
    from fx.web.api import stop_reason
    assert stop_reason({"passed": True}) == "全部通過"
    assert stop_reason({"stopped_at": "A1", "ruleset_id": "two_round_v2", "gates": {"A1": {
        "n_trades": 19, "threshold_trades": 30}}}) == "A1：19 筆 < 30"
    assert stop_reason({"stopped_at": "A1", "ruleset_id": "two_round_v2", "gates": {"A1": {
        "n_trades": 187, "threshold_trades": 30, "bootstrap": {"lower_bound": -1.94}}}}) == "A1：期望下界 -1.9 點（187 筆）"
    assert stop_reason({"stopped_at": 2, "gates": {"2": {"expectancy_pips": -0.76}}}) == "基準為正：每筆期望 -0.76 點"
    assert stop_reason({"stopped_at": "A3", "gates": {"A3": {"after_best_trade_trim_expectancy_pips": -21.0,
        "removed_best_trade_count": 9}}}) == "A3：去掉最好 9 筆後轉負（-21.0 點）"
    assert stop_reason({"stopped_at": 3, "gates": {"3": {"tiers": [{"name": "數據點差＋滑點 1.0 點", "passed": False}]}}}) \
        == "成本壓力：數據點差＋滑點 1.0 點下轉負"


# ── 控制台 P1-4：已被取代的版本標出且不算進需要你處理 ─────────────────────
def test_p1_4_superseded_config_lists_doc_217d():
    from fx.genflow.flow import superseded
    s = superseded()
    assert s["doc_217d_i01"]["by"] == "doc_6497_i01" and s["doc_217d_i02"]["by"] == "doc_6497_i02"


# ── COT 回家同步三處缺陷（菜單欄審查時實測照出）─────────────────────────
def _sync_module():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import cot_sync_live_head
    return cot_sync_live_head


def test_cot_sync_decodes_gbk_error_text():
    m = _sync_module()
    assert m._decode("系统找不到指定的路径。".encode("gbk")) == "系统找不到指定的路径。"
    assert m._decode('{"a":"中"}'.encode("utf-8")) == '{"a":"中"}'


def test_cot_sync_relative_python_is_under_worker_root():
    m = _sync_module()
    host = type("H", (), {"remote_root": ".fx-shadow-worker", "python": "runtime\\python.exe"})()
    assert m._remote_python(host) == ".fx-shadow-worker\\runtime\\python.exe"
    host.python = "C:\\py\\python.exe"
    assert m._remote_python(host) == "C:\\py\\python.exe"


def test_cot_sync_first_upload_falls_back_to_put(monkeypatch, tmp_path):
    m = _sync_module()
    sent = []

    def fake_run(command, *, input_text=None, timeout=60):
        sent.append(input_text.split()[0])
        if input_text.startswith("reput"):
            raise RuntimeError("remote COT sync command returned 1: stat remote: No such file or directory")
        return ""
    monkeypatch.setattr(m, "_run", fake_run)
    host = type("H", (), {"sftp_resume_command": lambda self: ["sftp"]})()
    f = tmp_path / "delta.zip"
    f.write_bytes(b"x")
    m._sftp_upload_resumable(host, f, ".fx-shadow-worker/cache/cot/.sync/x.zip")
    assert sent == ["reput", "put"]


# ── 控制台 P1-2：暫停原因三處同源 ────────────────────────────────
def test_p1_2_attach_pause_reasons_from_checkpoint(tmp_path):
    import json
    from fx.operations.manager_snapshot import _batch_detail, _batch_labels, attach_pause_reasons
    cp = tmp_path / ".cache" / "main-batch-coordinator" / "checkpoint.json"
    cp.parent.mkdir(parents=True)
    cp.write_text(json.dumps({"active_batch": {"number": 1, "plan_id": "p1",
                                               "paused_reason": "quota_unknown_or_below_25_percent_reserve"}}))
    rows = [{"id": "main:001", "kind": "main", "namespace": "main", "batch_number": 1, "state": "paused",
             "active": {"plan_id": "p1"}}, {"id": "main:002", "state": "queued"}]
    attach_pause_reasons(rows, tmp_path)
    _batch_labels(rows[0])
    assert "等待 Codex 額度" in _batch_detail(rows[0]) and rows[0]["pause_reason_label"] == "等待 Codex 額度"
    assert "pause_reason" not in rows[1]


# ── 控制台 P2-4：休市的補數步驟不因通用錯誤字串被判成「部分完成」 ─────────────
def test_p2_4_closed_pull_step_is_normal_with_receipt():
    from fx.operations.manager_snapshot import _pull_steps
    step = {"id": "fxcm_real03", "state": "closed", "error_summary": "步驟回傳非成功狀態：closed",
            "result": {"state": "closed", "closed_symbols": ["EURUSD", "XAUUSD"],
                       "receipt": "市場時段目前關閉；未建立補缺請求"}}
    [row] = _pull_steps({"steps": [step]})
    assert row["level"] == "normal" and row["outcome"] == "completed"
    assert row["detail"] == "市場時段目前關閉；未建立補缺請求"
    # 真的失敗仍然是失敗
    bad = {"id": "fxcm_real03", "state": "error", "error_summary": "步驟回傳非成功狀態：error", "result": {"state": "error"}}
    [row] = _pull_steps({"steps": [bad]})
    assert row["level"] == "failure"
