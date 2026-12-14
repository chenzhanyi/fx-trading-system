"""保留段成本模型 holdout_cost_real03_how_v1：全部用合成數據，不讀真 data/、不讀任何保留段成績。"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from fx.backtest.segments import HoldoutError, HoldoutPass, check_run
from fx.screen import holdout_cost as hc
from fx.screen.v2_second_round import (SecondRoundError, TransientSecondRoundError, _execute_family,
                                       _pin_holdout_cost, _production_holdout_provider)

EUR_SESSION = {"week_open": "Sun 17:00", "week_close": "Fri 17:00", "daily_break": None}
XAU_SESSION = {"week_open": "Sun 18:00", "week_close": "Fri 17:00", "daily_break": ["17:00", "18:00"]}
SPECS = {
    "EURUSD": {"pip_size": 0.0001, "contract_size": 100000, "min_lot": 0.01, "lot_step": 0.01,
               "quote_currency": "USD", "digits": 5, "session": EUR_SESSION},
    "XAUUSD": {"pip_size": 0.01, "contract_size": 100, "min_lot": 0.01, "lot_step": 0.01,
               "quote_currency": "USD", "digits": 3, "session": XAU_SESSION},
}
POINT = {"EURUSD": 1e-5, "XAUUSD": 1e-3}
DIGITS = {"EURUSD": 5, "XAUUSD": 3}
SEGMENTS = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
            "holdout": ["2024-01-01", None]}


def _spread_points(times: pd.DatetimeIndex) -> np.ndarray:
    """可辨識的逐桶點差：10 + 星期×24 + 小時（點）。"""
    return 10.0 + np.asarray(times.day_of_week) * 24 + np.asarray(times.hour)


def _real03_frame(weeks_from: list[str], n_weeks: int = 3, *, spread_shift: float = 0.0) -> pd.DataFrame:
    """每個起點後 n_weeks 週的每一分鐘，全部是實時根（冬令＋夏令都覆蓋時，所有必需桶都合格）。"""
    parts = []
    for start in weeks_from:
        times = pd.date_range(start, periods=n_weeks * 7 * 1440, freq="min", tz="UTC")
        parts.append(pd.DataFrame({"time": times, "backfill": False, "ask_rule": "live_avg",
                                   "spread_n": 5, "spread_avg": _spread_points(times) + spread_shift,
                                   "recv_time": times + pd.Timedelta(seconds=61)}))
    return pd.concat(parts, ignore_index=True)


def _frames(frame_fn) -> dict:
    out = {}
    for symbol in hc.SYMBOLS:
        f = frame_fn()
        f["point"], f["digits"] = POINT[symbol], DIGITS[symbol]
        out[symbol] = f
    return out


WINTER_SUMMER = ["2026-01-05T00:00:00Z", "2026-07-06T00:00:00Z"]
CUTOFF = "2026-07-27T00:00:00Z"
LADDER = {"gap_spread_v2_config_sha256": "0" * 64, "demo_source": "fxcm-usddemo02",
          "factor_rule": "max_1_median_real03_over_demo02_calibration_buckets", "minimum_factor": 1.0,
          "factor_calibration": "buckets_where_real03_and_demo02_both_meet_minutes_and_weeks",
          "demo_window": "all_live_minutes_before_cutoff",
          "screen_worst_pips": {"EURUSD": 1.6, "XAUUSD": 53.0}, "order": list(hc.TIERS),
          "real03_partial_floor": "max(real03_partial_median, next_tier_value)"}


_PROFILE_CACHE: dict = {}


def _profile():
    if not _PROFILE_CACHE:
        frames = _frames(lambda: _real03_frame(WINTER_SUMMER))
        report = hc.readiness(frames, SPECS, cutoff=CUTOFF, ladder=LADDER)
        assert report["ready"], report
        _PROFILE_CACHE["v"] = (json.dumps(hc.build_profile(frames, SPECS, cutoff=CUTOFF, ladder=LADDER)), report)
    text, report = _PROFILE_CACHE["v"]
    return json.loads(text), dict(report)


def _m1(times) -> pd.DataFrame:
    times = pd.DatetimeIndex(pd.to_datetime(times, utc=True))
    base = 1.1 + np.arange(len(times)) * 1e-5
    return pd.DataFrame({"time": times, "bid_open": base, "bid_high": base + 3e-5, "bid_low": base - 3e-5,
                         "bid_close": base + 1e-5, "ask_open": base + 1e-5, "ask_high": base + 4e-5,
                         "ask_low": base - 2e-5, "ask_close": base + 2e-5, "volume": 1.0, "source": "synthetic"})


# ── 必需桶與歸桶 ─────────────────────────────────────────
def test_required_buckets_are_the_dst_union_of_session_hours():
    eur = {hc.bucket_key(d, h) for d, h in hc.required_buckets(EUR_SESSION)}
    xau = {hc.bucket_key(d, h) for d, h in hc.required_buckets(XAU_SESSION)}
    # 週開市所在小時：夏令 21 UTC、冬令 22 UTC，兩個都是必需桶；週六不開市。
    assert {"Sun/21", "Sun/22", "Sun/23", "Fri/20", "Fri/21"} <= eur
    assert "Sun/20" not in eur and "Fri/22" not in eur and not any(k.startswith("Sat") for k in eur)
    assert len(eur) == 96 + 22 + 3
    # 黃金日內休市 17–18 紐約：冬令 22 UTC 休、夏令 21 UTC 休 ⟹ 聯集仍是 24 小時。
    assert {f"Mon/{h:02d}" for h in range(24)} <= xau and "Sun/21" not in xau and len(xau) == 96 + 22 + 2


def test_apply_keeps_mid_and_sets_each_minute_to_its_utc_bucket_across_dst_switch():
    profile, _ = _profile()
    # 美國 2024-03-10 07:00 UTC 轉夏令：前一週日開市在 22 UTC，當週日在 21 UTC。
    times = (list(pd.date_range("2024-03-03T22:00Z", periods=90, freq="min"))
             + list(pd.date_range("2024-03-10T21:00Z", periods=90, freq="min"))
             + list(pd.date_range("2024-03-08T20:30Z", periods=60, freq="min")))
    m1 = _m1(times)
    out = hc.apply(m1, "EURUSD", profile, start="2024-01-01", segments=SEGMENTS, spec=SPECS["EURUSD"])
    t = pd.DatetimeIndex(out["time"])
    expected = _spread_points(t) * POINT["EURUSD"]
    for f in hc.FIELDS:
        np.testing.assert_allclose((out[f"ask_{f}"] + out[f"bid_{f}"]) / 2,
                                   (m1[f"ask_{f}"] + m1[f"bid_{f}"]) / 2, rtol=0, atol=1e-12)
        np.testing.assert_allclose(out[f"ask_{f}"] - out[f"bid_{f}"], expected, rtol=0, atol=1e-12)
    sun21 = out[(t.day_of_week == 6) & (t.hour == 21)]
    assert len(sun21) == 60 and np.allclose(sun21["ask_open"] - sun21["bid_open"], (10 + 6 * 24 + 21) * 1e-5)
    assert set(out.columns) == set(m1.columns)


def test_rows_before_holdout_start_are_left_untouched():
    profile, _ = _profile()
    m1 = _m1(list(pd.date_range("2023-12-29T10:00Z", periods=30, freq="min"))
             + list(pd.date_range("2024-01-02T10:00Z", periods=30, freq="min")))
    out = hc.apply(m1, "EURUSD", profile, start="2024-01-01", segments=SEGMENTS, spec=SPECS["EURUSD"])
    pd.testing.assert_frame_equal(out.iloc[:30], m1.iloc[:30])
    assert not np.allclose(out["ask_open"].iloc[30:], m1["ask_open"].iloc[30:])


def test_missing_bucket_rejects_the_whole_run():
    profile, _ = _profile()
    profile = json.loads(json.dumps(profile))
    del profile["symbols"]["EURUSD"]["buckets"]["Tue/03"]
    m1 = _m1(pd.date_range("2024-01-02T02:58Z", periods=5, freq="min"))   # Tue 02:58–03:02
    with pytest.raises(hc.HoldoutCostError, match="Tue/03"):
        hc.apply(m1, "EURUSD", profile, start="2024-01-01", segments=SEGMENTS, spec=SPECS["EURUSD"])


def test_weekend_minute_outside_every_bucket_is_rejected_not_skipped():
    profile, _ = _profile()
    m1 = _m1(pd.date_range("2024-01-06T12:00Z", periods=2, freq="min"))   # 週六
    with pytest.raises(hc.HoldoutCostError, match="Sat/12"):
        hc.apply(m1, "EURUSD", profile, start="2024-01-01", segments=SEGMENTS, spec=SPECS["EURUSD"])


def test_development_or_validation_runs_through_the_module_raise():
    profile, _ = _profile()
    m1 = _m1(pd.date_range("2019-01-02T10:00Z", periods=5, freq="min"))
    for start in ("2015-01-01", "2021-06-01", "2023-12-31T23:59Z", None):
        with pytest.raises(hc.HoldoutCostError, match="只用於保留段"):
            hc.apply(m1, "EURUSD", profile, start=start, segments=SEGMENTS, spec=SPECS["EURUSD"])


def test_non_usd_quoted_symbol_is_refused_with_a_clear_error():
    profile, _ = _profile()
    jpy = {**SPECS["EURUSD"], "quote_currency": "JPY"}
    m1 = _m1(pd.date_range("2024-01-02T10:00Z", periods=2, freq="min"))
    for call in (lambda: hc.apply(m1, "USDJPY", profile, start="2024-01-01", segments=SEGMENTS, spec=jpy),
                 lambda: hc.check_symbol(profile, "USDJPY", jpy),
                 lambda: hc.model_config({**SPECS, "EURUSD": jpy})):
        with pytest.raises(hc.HoldoutCostError, match="只支持以美元報價"):
            call()
    with pytest.raises(hc.HoldoutCostError, match="沒有品種"):
        hc.check_symbol(profile, "GBPUSD", SPECS["EURUSD"])


# ── 樣本、合格條件、快照 ─────────────────────────────────
def test_sample_filter_counts_backfill_out_of_session_and_unmeasured_minutes():
    times = pd.date_range("2026-01-05T10:00Z", periods=6, freq="min")
    weekend = pd.date_range("2026-01-10T10:00Z", periods=2, freq="min")
    frame = pd.DataFrame({"time": list(times) + list(weekend) + [times[0]],
                          "backfill": [False, True, False, False, False, False, False, False, True],
                          "ask_rule": ["live_avg", "fill_spread_now", "live_avg", "fill_previous_sessions_median",
                                       "live_avg", "live_avg", "live_avg", "live_avg", "fill_spread_now"],
                          "spread_n": [3, 0, 0, 2, 4, 1, 1, 1, 0], "spread_avg": [7, 99, 99, 99, 9, 11, 5, 5, 99],
                          "point": 1e-5, "digits": 5})
    samples, counts = hc.qualifying_minutes(frame, EUR_SESSION)
    assert samples["spread_avg"].tolist() == [7.0, 9.0, 11.0]
    assert counts["backfill_excluded"] == 1 and counts["duplicate_rows_dropped"] == 1
    assert counts["out_of_session_excluded"] == 2
    assert counts["spread_n_zero_excluded"] == 1 and counts["ask_rule_not_live_avg_excluded"] == 1


def test_bucket_needs_sixty_minutes_from_three_distinct_weeks():
    def frame(weeks, minutes_per_week):
        rows = []
        for w in range(weeks):
            start = pd.Timestamp("2026-01-06T10:00Z") + pd.Timedelta(weeks=w)
            rows += list(pd.date_range(start, periods=minutes_per_week, freq="min"))
        return pd.DataFrame({"time": rows, "backfill": False, "ask_rule": "live_avg", "spread_n": 1,
                             "spread_avg": 5.0, "point": 1e-5, "digits": 5})
    for weeks, per_week, ok in ((2, 60, False), (3, 19, False), (3, 20, True)):
        samples, _ = hc.qualifying_minutes(frame(weeks, per_week), EUR_SESSION)
        assert (hc._bucket_qualified_at(samples) is not None) is ok


def test_winter_only_samples_leave_summer_buckets_to_the_screen_worst_spread():
    frames = _frames(lambda: _real03_frame(["2026-01-05T00:00:00Z"], n_weeks=4))
    report = hc.readiness(frames, SPECS, cutoff="2026-02-02T00:00:00Z", ladder=LADDER)
    assert report["ready"] and report["cutoff_utc"] == "2026-02-02T00:00:00+00:00"
    assert report["symbols"]["EURUSD"]["non_real03_buckets"] == {"Sun/21": "screen_worst"}
    assert report["symbols"]["XAUUSD"]["non_real03_buckets"] == {
        k: "screen_worst" for k in ("Mon/22", "Tue/22", "Wed/22", "Thu/22", "Sun/22")}
    assert report["symbols"]["EURUSD"]["tier_counts"] == {"real03": 120, "demo02_relaxed": 0, "screen_worst": 1}
    profile = hc.build_profile(frames, SPECS, cutoff="2026-02-02T00:00:00Z", ladder=LADDER)
    assert profile["symbols"]["EURUSD"]["buckets"]["Sun/21"]["spread_pips"] == pytest.approx(1.6)
    assert profile["symbols"]["XAUUSD"]["buckets"]["Mon/22"]["spread_pips"] == pytest.approx(53.0)
    assert profile["freeze_condition"] == hc.FREEZE_CONDITION
    assert profile["tier_counts"]["XAUUSD"]["screen_worst"] == 5
    hc.validate_profile(profile)


def _bucket_frame(start, weeks, minutes_per_week, spread, *, point=1e-5, digits=5):
    rows = []
    for w in range(weeks):
        rows += list(pd.date_range(pd.Timestamp(start) + pd.Timedelta(weeks=w), periods=minutes_per_week, freq="min"))
    return pd.DataFrame({"time": rows, "backfill": False, "ask_rule": "live_avg", "spread_n": 1,
                         "spread_avg": float(spread), "point": point, "digits": digits})


def _est(real, demo, minimum_factor=1.0, worst=1.6):
    real_s, _ = hc.qualifying_minutes(real, EUR_SESSION)
    demo_s = None if demo is None else hc.qualifying_minutes(demo, EUR_SESSION)[0]
    return hc._symbol_estimates(real_s, demo_s, EUR_SESSION, point=1e-5, digits=5, pip_size=1e-4,
                                worst_pips=worst, minimum_factor=minimum_factor)


def test_ladder_order_real03_then_demo02_times_factor_then_screen_worst():
    # 校準桶 Mon/10：Real03 6 點、Demo02 3 點 ⟹ 比值 2 ⟹ 係數 2。
    real = _bucket_frame("2026-01-05T10:00Z", 3, 20, 6)
    demo = pd.concat([_bucket_frame("2026-01-05T10:00Z", 3, 20, 3),
                      _bucket_frame("2026-01-06T11:00Z", 3, 20, 4)])      # Tue/11 只有 Demo02
    est = _est(real, demo)
    b = est["buckets"]
    assert b["Mon/10"]["source"] == "real03" and b["Mon/10"]["spread_avg_points_median"] == 6
    assert est["demo_to_real_factor"]["value"] == 2.0
    assert b["Tue/11"]["source"] == "demo02_relaxed" and b["Tue/11"]["spread_avg_points_median"] == 8
    assert b["Wed/12"]["source"] == "screen_worst" and b["Wed/12"]["spread_avg_points_median"] == pytest.approx(16)
    assert est["tier_counts"]["real03"] == 1 and est["tier_counts"]["demo02_relaxed"] == 1


def test_factor_never_narrows_and_needs_calibration_buckets():
    real = _bucket_frame("2026-01-05T10:00Z", 3, 20, 3)
    demo = pd.concat([_bucket_frame("2026-01-05T10:00Z", 3, 20, 6), _bucket_frame("2026-01-06T11:00Z", 3, 20, 4)])
    est = _est(real, demo)
    assert est["demo_to_real_factor"]["value"] == 1.0                     # 比值 0.5 ⟹ 夾到 1.0
    assert est["buckets"]["Tue/11"]["spread_avg_points_median"] == 4
    # 沒有校準桶（Real03 一個合格桶都沒有）⟹ 整個跳過 Demo02 這一級。
    est = _est(_bucket_frame("2026-01-05T10:00Z", 2, 20, 3), demo)
    assert est["demo_to_real_factor"]["value"] is None
    assert est["buckets"]["Tue/11"]["source"] == "screen_worst"


def test_demo02_bucket_needs_the_same_sixty_minutes_three_weeks_and_unit():
    real = _bucket_frame("2026-01-05T10:00Z", 3, 20, 6)
    calib = _bucket_frame("2026-01-05T10:00Z", 3, 20, 6)
    for demo_extra in (_bucket_frame("2026-01-06T11:00Z", 2, 30, 4),                  # 只有 2 週
                       _bucket_frame("2026-01-06T11:00Z", 3, 19, 4),                  # 57 分鐘
                       _bucket_frame("2026-01-06T11:00Z", 3, 20, 4, point=1e-4, digits=4)):  # 單位不同
        est = _est(real, pd.concat([calib, demo_extra]))
        assert est["buckets"]["Tue/11"]["source"] == "screen_worst"


def test_real03_partial_value_is_a_floor_for_lower_tiers():
    real = pd.concat([_bucket_frame("2026-01-05T10:00Z", 3, 20, 6),
                      _bucket_frame("2026-01-06T11:00Z", 2, 30, 40),       # Tue/11 未達門檻但點差 40
                      _bucket_frame("2026-01-07T12:00Z", 1, 10, 2)])       # Wed/12 未達門檻且點差 2
    demo = pd.concat([_bucket_frame("2026-01-05T10:00Z", 3, 20, 6), _bucket_frame("2026-01-06T11:00Z", 3, 20, 4)])
    b = _est(real, demo)["buckets"]
    assert b["Tue/11"]["source"] == "demo02_relaxed" and b["Tue/11"]["real03_floor_applied"]
    assert b["Tue/11"]["spread_avg_points_median"] == 40
    assert b["Wed/12"]["source"] == "screen_worst" and not b["Wed/12"]["real03_floor_applied"]
    assert b["Wed/12"]["spread_avg_points_median"] == pytest.approx(16)


def test_validate_rejects_a_fallback_bucket_below_its_floor_or_with_wrong_tier_value():
    frames = _frames(lambda: _real03_frame(["2026-01-05T00:00:00Z"], n_weeks=4))
    profile = hc.build_profile(frames, SPECS, cutoff="2026-02-02T00:00:00Z", ladder=LADDER)
    for mutate in (lambda b: b.update(spread_avg_points_median=1.0, spread_price=1e-5),
                   lambda b: b.update(real03_partial_median_points=99.0),
                   lambda b: b.update(source="real03")):
        bad = json.loads(json.dumps(profile))
        mutate(bad["symbols"]["EURUSD"]["buckets"]["Sun/21"])
        with pytest.raises(hc.HoldoutCostError, match="Sun/21"):
            hc.validate_profile(bad)


def test_ladder_reuses_the_gap_spread_v2_config_and_matches_screen_worst():
    from fx.bridge.hourly_spread import PROFILE_CONFIG
    import hashlib
    ladder = hc.load_ladder()
    assert ladder["gap_spread_v2_config_sha256"] == hashlib.sha256(PROFILE_CONFIG.read_bytes()).hexdigest()
    assert ladder["screen_worst_pips"] == {"EURUSD": 1.6, "XAUUSD": 53.0}
    assert ladder["demo_source"] == "fxcm-usddemo02" and ladder["minimum_factor"] == 1.0


def test_profile_is_reproducible_and_uses_only_minutes_before_the_cutoff():
    profile, report = _profile()
    assert report["cutoff_utc"] == pd.Timestamp(CUTOFF).isoformat()
    # 截止之後再來的分鐘（點差完全不同）不影響快照。
    later = _frames(lambda: pd.concat([_real03_frame(WINTER_SUMMER),
                                       _real03_frame(["2026-08-03T00:00:00Z"], 2, spread_shift=500)]))
    again = hc.build_profile(later, SPECS, cutoff=CUTOFF, ladder=LADDER)
    assert hc.profile_sha256(again) == hc.profile_sha256(profile)
    bucket = profile["symbols"]["XAUUSD"]["buckets"]["Tue/05"]
    assert bucket["source"] == "real03" and bucket["spread_avg_points_median"] == 10 + 1 * 24 + 5
    assert bucket["spread_price"] == pytest.approx(39 * 1e-3) and bucket["spread_pips"] == pytest.approx(3.9)
    assert bucket["real03_weeks"] >= 3 and bucket["real03_minutes"] >= 60
    assert profile["tier_counts"]["EURUSD"] == {"real03": 121, "demo02_relaxed": 0, "screen_worst": 0}
    excluded = profile["symbols"]["EURUSD"]["excluded"]
    assert {"backfill_excluded", "out_of_session_excluded"} <= set(excluded)
    assert profile["symbols"]["EURUSD"]["sample_end_utc"] < CUTOFF.replace("Z", "+00:00")
    assert hc.proposed_cutoff("2026-12-14T15:10:00Z") == pd.Timestamp("2026-12-14T14:00:00Z")
    assert hc.proposed_cutoff("2026-12-14T15:20:00Z") == pd.Timestamp("2026-12-14T15:00:00Z")


def test_freeze_is_write_once_content_addressed_and_tamper_evident(tmp_path):
    store = tmp_path / "state" / "holdout-cost"
    with pytest.raises(hc.HoldoutCostError, match="尚未凍結"):
        hc.active_profile(store)
    profile, report = _profile()
    sha, path = hc.freeze(profile, store)
    assert path == store / sha / "profile.json" and hc.active_profile(store) == (sha, profile)
    assert hc.freeze(profile, store) == (sha, path)
    other = json.loads(json.dumps(profile))
    other["cutoff_utc"] = (pd.Timestamp(report["cutoff_utc"]) + pd.Timedelta(hours=1)).isoformat()
    with pytest.raises(hc.HoldoutCostError, match="另一份凍結快照"):
        hc.freeze(other, store)
    path.write_bytes(path.read_bytes().replace(b'"spread_price": 0.', b'"spread_price": 1.', 1))
    with pytest.raises(hc.HoldoutCostError, match="SHA 不符"):
        hc.active_profile(store)


# ── 第二輪接線 ───────────────────────────────────────────
def _alpha():
    return {"symbol": "EURUSD", "family_id": "alpha", "version_id": "alpha_i01:v1",
            "strategy_code": "alpha_i01", "strategy_version": 1, "first_round_floor_pips": 0.1, "shadow": {}}


def _registered(path):
    from fx.screen.v2_lineage import LineageLedger
    from fx.screen.v2_rules import snapshot_for_submission
    db = LineageLedger(path)
    fp = {"sheet_sha256": "1" * 64, "code_sha256": "2" * 64}
    db.register_family("EURUSD", "alpha", "B", {"references": [{"uri": "original-idea:alpha", "sha256": "1" * 64}]},
                       version_evidence={"tunable_parameters": True,
                                         "references": [{"uri": "rule-sheet:alpha", "sha256": "2" * 64}]},
                       strategy_code="alpha_i01", version_id="alpha_i01:v1", freeze_fingerprints=fp)
    db.reserve_first_round("EURUSD", "alpha", "alpha_i01:v1", "screen-request", fp, snapshot_for_submission())
    return db


def _rules():
    from fx.screen import v2_rules
    cfg = v2_rules.load_rules().config
    cfg["enabled"] = True
    return v2_rules.RulesSnapshot("two_round_v2", True, v2_rules.canonical_hash(cfg),
                                  v2_rules.canonical_json(cfg), "v2")


def test_unfrozen_profile_rejects_the_reservation_before_it_is_made(tmp_path):
    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    db = _registered(ledger_path)
    with pytest.raises(SecondRoundError, match="保留段成本模型未就緒"):
        _execute_family("alpha", "EURUSD", settings={}, rules=_rules(), ledger=db, ledger_path=ledger_path,
                        audit_path=audit_path, qualification_provider=lambda *a, **k: _alpha(),
                        holdout_provider=lambda *a, **k: pytest.fail("must not run"),
                        now=datetime(2026, 12, 14, tzinfo=timezone.utc),
                        preflight=lambda q, s: _pin_holdout_cost(q, store=tmp_path / "empty-store"))
    with db._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM holdout_reservations").fetchone()[0] == 0
    assert not audit_path.exists()


def test_new_audit_events_carry_cost_basis_and_prior_lines_stay_legacy(tmp_path):
    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    db = _registered(ledger_path)
    store = tmp_path / "store"
    sha, _ = hc.freeze(_profile()[0], store)  # noqa
    legacy_line = json.dumps({"event": "complete", "family_id": "older", "holdout": {"n_trades": 9}}) + "\n"
    audit_path.write_text(legacy_line, encoding="utf-8")

    def provider(q, reservation, **kwargs):
        db.consume_holdout(reservation.reservation_id, symbol="EURUSD", family_id="alpha",
                           version_id="alpha_i01:v1", strategy_code="alpha_i01")
        return {"n_trades": 30, "expectancy_pips": 0.2, "gross_pips": 9.0, "cost_pips": 3.0, "net_pips": 6.0}

    report = _execute_family("alpha", "EURUSD", settings={}, rules=_rules(), ledger=db, ledger_path=ledger_path,
                             audit_path=audit_path, qualification_provider=lambda *a, **k: _alpha(),
                             holdout_provider=provider, now=datetime(2026, 12, 14, tzinfo=timezone.utc),
                             preflight=lambda q, s: _pin_holdout_cost(q, store=store))
    lines = audit_path.read_text(encoding="utf-8").splitlines(keepends=True)
    assert lines[0] == legacy_line
    events = [json.loads(x) for x in lines]
    assert hc.legacy_or_model_id(events[0]) == hc.LEGACY_MODEL_ID
    for event in events[1:]:
        assert event["cost_model_id"] == hc.MODEL_ID and event["profile_sha256"] == sha
        assert hc.legacy_or_model_id(event) == hc.MODEL_ID
    assert report["holdout"]["gross_pips"] == 9.0 and report["holdout"]["cost_pips"] == 3.0


def test_provider_without_pinned_profile_stops_before_reading_market(tmp_path, monkeypatch):
    monkeypatch.setattr("fx.data.store.read_m1", lambda *a, **k: pytest.fail("must not read M1"))
    with pytest.raises(TransientSecondRoundError, match="保留段成本快照"):
        _production_holdout_provider({**_alpha(), "first_round_record": {}}, object(),
                                     settings={}, ledger_path=tmp_path / "x.sqlite3")


def test_usage_log_records_the_cost_basis_and_rejects_partial_fields(tmp_path):
    log = tmp_path / "holdout_usage.log"
    full = HoldoutPass("ma_cross", log_path=log, cost_model_id=hc.MODEL_ID, profile_sha256="a" * 64,
                       profile_cutoff_utc="2026-12-01T00:00:00+00:00")
    assert check_run(SEGMENTS, "2024-01-01", "2024-02-01", full, symbol="EURUSD", timeframe="H1")
    fields = log.read_text(encoding="utf-8").strip().split("\t")
    assert fields[6:] == [hc.MODEL_ID, "a" * 64, "2026-12-01T00:00:00+00:00"]
    legacy = HoldoutPass("ma_cross", log_path=log)
    check_run(SEGMENTS, "2024-01-01", "2024-02-01", legacy, symbol="EURUSD", timeframe="H1")
    assert len(log.read_text(encoding="utf-8").splitlines()[-1].split("\t")) == 6
    before = log.read_bytes()
    with pytest.raises(HoldoutError, match="三欄"):
        check_run(SEGMENTS, "2024-01-01", "2024-02-01", HoldoutPass("ma_cross", log_path=log, cost_model_id=hc.MODEL_ID),
                  symbol="EURUSD", timeframe="H1")
    assert log.read_bytes() == before


def test_first_round_and_shadow_paths_never_use_the_holdout_cost_model():
    """舊結論不變：開發段／驗證段的篩選、影子、引擎與成本檔都不引用本模組；DEP_FILES 未納入它。"""
    from fx.data.config import ROOT
    from fx.stratgen.freeze import DEP_FILES
    assert "src/fx/screen/holdout_cost.py" not in DEP_FILES
    users = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "src" / "fx").rglob("*.py")
                   if "holdout_cost" in p.read_text(encoding="utf-8")
                   and p.name not in ("holdout_cost.py",))
    assert users == ["src/fx/cli.py", "src/fx/screen/core.py", "src/fx/screen/v2_second_round.py"]
    core = (ROOT / "src/fx/screen/core.py").read_text(encoding="utf-8")
    assert core.count("holdout_cost") == 1   # 只在 SCREEN_FILES 指紋清單裡
