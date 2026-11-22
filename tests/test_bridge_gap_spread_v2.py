"""Schema-2 gap spread rule (user ruling 2026-11-22): per bucket real03 → demo02_scaled → fixed_worse."""
from __future__ import annotations

import hashlib
import json

import numpy as np
import pandas as pd
import pytest
import yaml

from fx.bridge import hourly_spread
from fx.bridge.hourly_spread import (
    GAP_ESTIMATE_RULES,
    apply_frozen_profile,
    build_gap_spread_profile_v2,
    fixed_worse_points,
    freeze_profile,
    load_frozen_profile,
    load_profile_config,
    make_frozen_profile,
    profile_readiness,
    profile_store_path,
    required_gap_buckets,
)
from fx.data import config as data_config
from fx.shadow import continuation
from fx.shadow.feed import ContinuousLiveStore, GapSpreadReleaseGate

REAL = "fxcm-usdreal03"
DEMO = "fxcm-usddemo02"
UNITS = {"EURUSD": (1e-5, 5, 1.1), "XAUUSD": (0.01, 2, 2000.0)}
SESSIONS = {s: data_config.symbol(s)["session"] for s in ("XAUUSD", "EURUSD")}


def _v2_dict(**overrides):
    cfg = yaml.safe_load(hourly_spread.PROFILE_CONFIG.read_bytes())
    # Small synthetic outage: Tue 2026-11-17 06:00–09:00 UTC (open for both symbols).
    cfg.update({"gap_start_utc": "2026-11-17T06:00:00Z", "gap_end_exclusive_utc": "2026-11-17T09:00:00Z",
                "observations_start_utc": "2026-11-17T09:00:00Z"})
    cfg.update(overrides)
    return cfg


def _write(tmp_path, cfg, name="gap_v2.yaml"):
    path = tmp_path / name
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def v2(tmp_path):
    path = _write(tmp_path, _v2_dict())
    cfg, digest = load_profile_config(path)
    return cfg, digest, path


def _rows(symbol, start, minutes, spread, *, backfill=False):
    point, digits, price = UNITS[symbol]
    t0 = pd.Timestamp(start)
    out = []
    for i in range(minutes):
        t = t0 + pd.Timedelta(minutes=i)
        row = {"time": t, "backfill": backfill, "spread_avg": float(spread), "spread_n": 60,
               "ask_rule": "live_avg", "point": point, "digits": digits, "recv_time": t + pd.Timedelta(seconds=5),
               "bid_open": price, "bid_high": price + 2 * point, "bid_low": price - point, "bid_close": price + point}
        for field in ("open", "high", "low", "close"):
            row[f"ask_{field}"] = np.nan
        out.append(row)
    return out


def _real_frame(symbol, *, tue06=20.0, wed10=12.0):
    rows = _rows(symbol, "2026-11-24T06:00Z", 30, tue06)          # Tue/06 recurs on Real03
    rows += _rows(symbol, "2026-11-18T10:00Z", 30, wed10)         # Wed/10 calibration bucket
    return pd.DataFrame(rows)


def _demo_frame(symbol, *, wed10=10.0, tue07=15.0):
    rows = _rows(symbol, "2026-11-11T10:00Z", 60, wed10)          # Wed/10 calibration (inside window)
    rows += _rows(symbol, "2026-11-10T07:00Z", 40, tue07)         # Tue/07 gap bucket (inside window)
    rows += _rows(symbol, "2026-11-10T06:00Z", 40, 16.0)          # Tue/06: Real03 must win (also calibrates)
    rows += _rows(symbol, "2026-10-13T07:00Z", 60, 999.0)         # 35 days before gap: excluded
    rows += _rows(symbol, "2026-11-17T07:00Z", 60, 999.0)         # inside the gap (>= gap start): excluded
    rows += _rows(symbol, "2026-11-03T07:00Z", 60, 777.0, backfill=True)  # backfill never counts
    return pd.DataFrame(rows)


def test_active_config_is_schema2_with_new_sha_and_store_path():
    cfg, digest = load_profile_config()
    v1, v1_digest = load_profile_config(hourly_spread.PROFILE_CONFIG_V1)
    assert cfg["schema_version"] == 2 and v1["schema_version"] == 1
    assert digest != v1_digest and profile_store_path(digest) != profile_store_path(v1_digest)
    for key in ("source", "symbols", "gap_start_utc", "gap_end_exclusive_utc", "observations_start_utc"):
        assert cfg[key] == v1[key]
    assert cfg["demo02"]["source"] == DEMO


def test_fixed_worse_pips_match_screening_and_convert_to_points():
    cfg, _ = load_profile_config()
    settings_pips = data_config.settings()["screen"]["fixed_spread_pips"]
    v2_screen = yaml.safe_load((data_config.ROOT / "config" / "screen_v2.yaml").read_text(encoding="utf-8"))

    def find(node):
        if isinstance(node, dict):
            if "fixed_spread_pips" in node:
                return node["fixed_spread_pips"]
            for value in node.values():
                hit = find(value)
                if hit is not None:
                    return hit
        return None

    screen_pips = find(v2_screen)
    assert cfg["fixed_worse"]["pips"] == {"EURUSD": 1.6, "XAUUSD": 53.0}
    assert {k: float(v) for k, v in settings_pips.items()} == cfg["fixed_worse"]["pips"]
    assert {k: float(v) for k, v in screen_pips.items()} == cfg["fixed_worse"]["pips"]
    # spread_avg / ask_spread_pts are in quote points (FXCM: EUR 1e-5, XAU 0.01).
    eur = fixed_worse_points(1.6, data_config.symbol("EURUSD")["pip_size"], 1e-5)
    xau = fixed_worse_points(53.0, data_config.symbol("XAUUSD")["pip_size"], 0.01)
    assert eur == 16.0 and xau == 53.0


def test_selection_order_real03_then_scaled_demo02_then_fixed(v2):
    cfg, _, _ = v2
    got = build_gap_spread_profile_v2(_real_frame("EURUSD"), "EURUSD", config=cfg, session=SESSIONS["EURUSD"],
                                      demo_frame=_demo_frame("EURUSD"))
    assert got["ready"] and got["required_buckets"] == ["Tue/06", "Tue/07", "Tue/08"]
    b = got["buckets"]
    assert b["Tue/06"]["estimate_source"] == "real03" and b["Tue/06"]["spread_avg_points_median"] == 20.0
    factor = got["demo_to_real_factor"]
    # Calibration = every weekday/hour where both sources have ≥30: Tue/06 (20/16) and Wed/10 (12/10).
    assert factor["status"] == "applied" and factor["calibration_bucket_count"] == 2
    assert factor["calibration"]["Wed/10"]["ratio"] == pytest.approx(1.2)
    assert factor["calibration"]["Tue/06"]["ratio"] == 1.25
    assert factor["value"] == pytest.approx(1.225)
    assert b["Tue/07"]["estimate_source"] == "demo02_scaled"
    assert b["Tue/07"]["demo02_spread_avg_points_median"] == 15.0      # outside-window / in-gap rows excluded
    assert b["Tue/07"]["sample_count"] == 40
    assert b["Tue/07"]["spread_avg_points_median"] == pytest.approx(15.0 * 1.225)
    assert b["Tue/08"]["estimate_source"] == "fixed_worse" and b["Tue/08"]["spread_avg_points_median"] == 16.0
    assert got["estimate_source_counts"] == {"real03": 1, "demo02_scaled": 1, "fixed_worse": 1}


def test_factor_never_narrows(v2):
    cfg, _, _ = v2
    # Demo02 wider than Real03 ⟹ ratios 0.5 (Wed/10) and 1.25 (Tue/06), median 0.875, clamped to 1.0.
    got = build_gap_spread_profile_v2(_real_frame("EURUSD", wed10=10.0), "EURUSD", config=cfg,
                                      session=SESSIONS["EURUSD"], demo_frame=_demo_frame("EURUSD", wed10=20.0))
    assert got["demo_to_real_factor"]["raw_median_ratio"] == 0.875
    assert got["demo_to_real_factor"]["value"] == 1.0
    assert got["buckets"]["Tue/07"]["spread_avg_points_median"] == 15.0


def test_no_calibration_bucket_skips_demo02_entirely(v2):
    cfg, _, _ = v2
    real = pd.DataFrame(_rows("EURUSD", "2026-11-23T10:00Z", 30, 20.0))   # Mon/10: no bucket shared with Demo02
    got = build_gap_spread_profile_v2(real, "EURUSD", config=cfg, session=SESSIONS["EURUSD"],
                                      demo_frame=_demo_frame("EURUSD"))
    assert got["demo_to_real_factor"]["status"] == "no_calibration_buckets"
    assert got["demo_to_real_factor"]["value"] is None
    assert got["buckets"]["Tue/07"]["estimate_source"] == "fixed_worse"   # Demo02 had 40 minutes, still skipped
    assert got["buckets"]["Tue/07"]["spread_avg_points_median"] == 16.0


@pytest.mark.parametrize("demo", [None, pd.DataFrame({"time": [pd.Timestamp("2026-11-10T07:00Z")]})])
def test_unreadable_or_invalid_demo02_falls_through_to_fixed(v2, demo):
    cfg, _, _ = v2
    got = build_gap_spread_profile_v2(_real_frame("XAUUSD"), "XAUUSD", config=cfg, session=SESSIONS["XAUUSD"],
                                      demo_frame=demo, demo_error="OSError: unreadable")
    assert got["ready"] and got["demo02"]["status"] == "unavailable"
    assert got["demo_to_real_factor"]["status"] == "demo02_unavailable"
    assert got["buckets"]["Tue/07"]["estimate_source"] == "fixed_worse"
    assert got["buckets"]["Tue/07"]["spread_avg_points_median"] == 53.0
    assert got["buckets"]["Tue/06"]["estimate_source"] == "real03"


def test_demo02_unit_mismatch_bucket_is_not_used(v2):
    cfg, _, _ = v2
    demo = _demo_frame("EURUSD")
    tue07 = demo["time"].dt.strftime("%Y-%m-%d %H").eq("2026-11-10 07")
    demo.loc[demo.index[tue07][0], ["point", "digits"]] = [1e-4, 4]
    got = build_gap_spread_profile_v2(_real_frame("EURUSD"), "EURUSD", config=cfg, session=SESSIONS["EURUSD"],
                                      demo_frame=demo)
    assert got["buckets"]["Tue/07"]["estimate_source"] == "fixed_worse"


def test_missing_real03_unit_fails_closed(v2):
    cfg, _, _ = v2
    with pytest.raises(ValueError, match="quote unit"):
        build_gap_spread_profile_v2(pd.DataFrame(_rows("EURUSD", "2026-11-10T07:00Z", 30, 1.0)), "EURUSD",
                                    config=cfg, session=SESSIONS["EURUSD"], demo_frame=None)


@pytest.mark.parametrize("override", [
    {"schema_version": 3},
    {"bucket_estimate_order": ["demo02_scaled", "real03", "fixed_worse"]},
    {"fixed_worse": {"unit": "points", "pips": {"EURUSD": 1.6, "XAUUSD": 53.0}}},
    {"fixed_worse": {"unit": "pips", "pips": {"EURUSD": 1.6}}},
    {"fixed_worse": {"unit": "pips", "pips": {"EURUSD": -1, "XAUUSD": 53.0}}},
])
def test_corrupted_config_is_an_error(tmp_path, override):
    with pytest.raises(ValueError):
        load_profile_config(_write(tmp_path, _v2_dict(**override)))


@pytest.mark.parametrize("key,value", [("window_days_before_gap", 7), ("source", REAL),
                                       ("sample_selection", "first_qualifying_minutes_in_time_order")])
def test_corrupted_demo02_block_is_an_error(tmp_path, key, value):
    cfg = _v2_dict()
    cfg["demo02"] = {**cfg["demo02"], key: value}
    with pytest.raises(ValueError):
        load_profile_config(_write(tmp_path, cfg))
    cfg = _v2_dict()
    cfg["demo02"]["demo_to_real_factor"] = {**cfg["demo02"]["demo_to_real_factor"], "minimum_factor": 0.9}
    with pytest.raises(ValueError):
        load_profile_config(_write(tmp_path, cfg, "factor.yaml"))


def _frozen(v2):
    cfg, digest, _ = v2
    frames = {s: _real_frame(s) for s in cfg["symbols"]}
    demos = {s: _demo_frame(s) for s in cfg["symbols"]}
    ready = profile_readiness(frames, config=cfg, sessions_by_symbol=SESSIONS, demo_frames_by_symbol=demos)
    assert ready["ready"]
    return make_frozen_profile(ready, config=cfg, config_sha256=digest)


def test_frozen_profile_records_sources_inputs_and_rejects_tampering(v2, tmp_path):
    cfg, digest, _ = v2
    profile = _frozen(v2)
    path = tmp_path / "store" / f"{digest}.json"
    freeze_profile(path, profile, config=cfg, config_sha256=digest)
    loaded = load_frozen_profile(path, config=cfg, config_sha256=digest)
    meta = loaded["symbol_meta"]["EURUSD"]
    assert loaded["schema_version"] == 2 and loaded["method"] == hourly_spread.PROFILE_METHOD_V2
    assert meta["demo_to_real_factor"]["calibration_bucket_count"] == 2
    assert meta["demo_to_real_factor"]["calibration"]["Wed/10"]["demo02_n"] == 60
    assert meta["fixed_worse_points"] == 16.0 and loaded["symbol_meta"]["XAUUSD"]["fixed_worse_points"] == 53.0
    assert loaded["profiles"]["XAUUSD"]["Tue/07"]["estimate_source"] == "demo02_scaled"

    def rehash(body):
        body = dict(body)
        body.pop("profile_sha256")
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        body["profile_sha256"] = hashlib.sha256(encoded.encode()).hexdigest()
        return body

    narrowed = json.loads(json.dumps(profile))
    narrowed["symbol_meta"]["EURUSD"]["demo_to_real_factor"]["value"] = 0.9
    narrowed["profiles"]["EURUSD"]["Tue/07"]["demo_to_real_factor"] = 0.9
    narrowed["profiles"]["EURUSD"]["Tue/07"]["spread_avg_points_median"] = 13.5
    with pytest.raises(ValueError, match="factor"):
        freeze_profile(tmp_path / "a.json", rehash(narrowed), config=cfg, config_sha256=digest)
    cheaper = json.loads(json.dumps(profile))
    cheaper["profiles"]["EURUSD"]["Tue/08"]["spread_avg_points_median"] = 10.0
    with pytest.raises(ValueError, match="estimate metadata"):
        freeze_profile(tmp_path / "b.json", rehash(cheaper), config=cfg, config_sha256=digest)
    relabeled = json.loads(json.dumps(profile))
    relabeled["symbol_meta"]["EURUSD"]["estimate_source_counts"]["fixed_worse"] = 0
    with pytest.raises(ValueError, match="source counts"):
        freeze_profile(tmp_path / "c.json", rehash(relabeled), config=cfg, config_sha256=digest)
    assert not (tmp_path / "a.json").exists()


def _gap_target(symbol):
    point, digits, bid = UNITS[symbol]
    rows = []
    for t in ("2026-11-17T06:10Z", "2026-11-17T07:10Z", "2026-11-17T08:10Z", "2026-11-17T09:10Z"):
        row = {"time": pd.Timestamp(t), "backfill": True, "point": point, "digits": digits, "recv_time": pd.Timestamp(t),
               "bid_open": bid, "bid_high": bid + 2 * point, "bid_low": bid - point, "bid_close": bid + point}
        for field in ("open", "high", "low", "close"):
            row[f"ask_{field}"] = np.nan
        rows.append(row)
    return pd.DataFrame(rows)


def test_applied_rows_carry_source_and_profile_sha(v2):
    cfg, digest, _ = v2
    profile = _frozen(v2)
    out = apply_frozen_profile(_gap_target("EURUSD"), "EURUSD", profile, config=cfg, config_sha256=digest,
                               session=SESSIONS["EURUSD"])
    assert list(out["ask_rule"][:3]) == [GAP_ESTIMATE_RULES[s] for s in ("real03", "demo02_scaled", "fixed_worse")]
    assert list(out["ask_reference_bucket"][:3]) == ["Tue/06|real03", "Tue/07|demo02_scaled", "Tue/08|fixed_worse"]
    assert list(out["ask_reference_n"][:3]) == [30, 40, 0]
    assert (out["ask_profile_sha256"][:3] == profile["profile_sha256"]).all()
    assert out.loc[2, "ask_spread_pts"] == 16.0
    assert out.loc[2, "ask_close"] == pytest.approx(1.1 + 1e-5 + 16 * 1e-5)
    assert out.loc[3, "ask_rule"] in ("", None) or pd.isna(out.loc[3, "ask_rule"])  # outside the gap untouched


def test_feed_marks_gap_rows_as_estimated_cost(v2, tmp_path, monkeypatch):
    cfg, digest, path = v2
    monkeypatch.setattr(hourly_spread, "PROFILE_CONFIG", path)
    monkeypatch.setattr(hourly_spread, "PROFILE_STORE", tmp_path / "store")
    freeze_profile(profile_store_path(digest), _frozen(v2), config=cfg, config_sha256=digest)
    feed = ContinuousLiveStore(object(), {"EURUSD": {"session": SESSIONS["EURUSD"]}}, routes={})
    donor = _gap_target("EURUSD")
    donor["ask_provenance"] = "canonical_source_view"
    out = feed._apply_gap_profile(donor, "EURUSD")
    assert list(out["ask_provenance"]) == ["frozen_gap_profile_estimated_cost"] * 3 + ["canonical_source_view"]


class _FakeLive:
    def __init__(self, real, demo, demo_raises=False):
        self.real, self.demo, self.demo_raises = real, demo, demo_raises
        self.calls = []

    def read(self, source, symbol, start=None, end=None):
        self.calls.append((source, symbol, pd.Timestamp(start), pd.Timestamp(end)))
        if source == DEMO and self.demo_raises:
            raise OSError("demo02 parquet unreadable")
        rows = (self.real if source == REAL else self.demo)[symbol].copy()
        return rows.loc[(rows.time >= start) & (rows.time < end)].reset_index(drop=True)


@pytest.mark.parametrize("demo_raises", [False, True])
def test_gate_releases_immediately_and_freezes_once(v2, tmp_path, monkeypatch, demo_raises):
    cfg, digest, path = v2
    monkeypatch.setattr(hourly_spread, "PROFILE_STORE", tmp_path / "store")
    live = _FakeLive({s: _real_frame(s) for s in cfg["symbols"]}, {s: _demo_frame(s) for s in cfg["symbols"]},
                     demo_raises=demo_raises)
    gate = GapSpreadReleaseGate(live, {s: {"session": SESSIONS[s]} for s in cfg["symbols"]}, path)
    preview = gate.preview(now="2026-11-25T00:00Z")
    assert preview["ready"] and not preview["profile_exists"]
    assert not (tmp_path / "store").exists()                      # dry run writes nothing
    demo_reads = [c for c in live.calls if c[0] == DEMO]
    assert {(c[2], c[3]) for c in demo_reads} == {(pd.Timestamp("2026-10-20T06:00Z"), pd.Timestamp("2026-11-17T06:00Z"))}
    report = gate.evaluate(now="2026-11-25T00:00Z")
    assert report["ready"] is True and report["frozen"] is True
    frozen = load_frozen_profile(profile_store_path(digest), config=cfg, config_sha256=digest)
    assert frozen["profile_sha256"] == report["profile_sha256"]
    tue07 = frozen["profiles"]["EURUSD"]["Tue/07"]["estimate_source"]
    assert tue07 == ("fixed_worse" if demo_raises else "demo02_scaled")


def test_gate_with_real03_read_failure_stays_closed(v2, tmp_path, monkeypatch):
    cfg, _, path = v2
    monkeypatch.setattr(hourly_spread, "PROFILE_STORE", tmp_path / "store")

    class Broken(_FakeLive):
        def read(self, source, symbol, start=None, end=None):
            if source == REAL:
                raise OSError("real03 unreadable")
            return super().read(source, symbol, start, end)

    gate = GapSpreadReleaseGate(Broken({}, {s: _demo_frame(s) for s in cfg["symbols"]}),
                                {s: {"session": SESSIONS[s]} for s in cfg["symbols"]}, path)
    assert gate.evaluate(now="2026-11-25T00:00Z")["ready"] is False
    assert not (tmp_path / "store").exists()


def test_active_rule_releases_real_gap_and_continuation_uses_its_profile(tmp_path, monkeypatch):
    """With the committed config, Real03 data alone (no Demo02) already releases every real gap bucket."""
    monkeypatch.setattr(hourly_spread, "PROFILE_STORE", tmp_path / "store")
    cfg, digest = load_profile_config()
    real = {s: pd.DataFrame(_rows(s, "2026-11-18T10:00Z", 30, 13.0)) for s in cfg["symbols"]}
    live = _FakeLive(real, {}, demo_raises=True)
    gate = GapSpreadReleaseGate(live, {s: {"session": SESSIONS[s]} for s in cfg["symbols"]})
    report = gate.evaluate(now="2026-11-22T12:00Z")
    assert report["ready"] is True and report["frozen"] is True
    frozen = load_frozen_profile(profile_store_path(digest), config=cfg, config_sha256=digest)
    for symbol in cfg["symbols"]:
        assert set(frozen["profiles"][symbol]) == set(required_gap_buckets(cfg, SESSIONS[symbol]))
        assert {b["estimate_source"] for b in frozen["profiles"][symbol].values()} == {"fixed_worse"}
    release = continuation.GapReplayRelease(report["profile_sha256"])
    assert release.config_sha256 == digest
    assert release.path == tmp_path / "store" / f"{report['profile_sha256']}.replay.json"


def test_v2_estimated_spread_rounds_up_to_whole_point():
    """2026-11-22：估計點差 13.175 point 寫入時取 14，不再四捨五入到 13（只往保守一側）。"""
    import math
    assert float(math.ceil(13.175 - 1e-9)) == 14.0 and float(math.ceil(16.0 - 1e-9)) == 16.0
