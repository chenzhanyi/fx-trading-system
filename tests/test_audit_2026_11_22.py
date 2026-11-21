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
