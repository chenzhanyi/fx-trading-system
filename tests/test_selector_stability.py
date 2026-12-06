import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from fx.selector.stability import (Candidate, correlation_matrix, load_candidates, metrics,
                                   rank, report, stability_score, walk_forward)


def _days(start="2015-01-01", end="2021-01-01"):
    return pd.date_range(start, end, freq="D", inclusive="left")


def _write(root: Path, code, values: pd.Series, *, symbol="EURUSD", passed=True, end="2021-01-01T00:00:00+00:00"):
    d = root / "strategies" / code
    d.mkdir(parents=True)
    daily = {f"{i.date().isoformat()}": float(v) for i, v in values.items()}
    rec = {"code": code, "name": code, "symbol": symbol, "first_round_passed": passed,
           "stopped_at": None, "lineage": {"family_id": "f1"},
           "correlation_series": {"start": "2015-01-01T00:00:00+00:00", "end_exclusive": end,
                                  "unit": "weighted_expectancy_pips_by_utc_close_date", "daily": daily}}
    (d / "篩選記錄.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")


def _series(monthly_vals):
    """每月 15 日放一筆損益。"""
    s = pd.Series(0.0, index=_days())
    for i, v in enumerate(monthly_vals):
        s[pd.Timestamp("2015-01-15") + pd.DateOffset(months=i)] = v
    return s


def _rng_months(seed, mean, sd, n=72):
    return np.random.default_rng(seed).normal(mean, sd, n)


def _cand(code, vals, symbol="EURUSD"):
    idx = pd.date_range("2015-01-31", periods=len(vals), freq="ME")
    return Candidate(code, code, symbol, None, True, None, pd.Series(vals, index=idx))


@pytest.fixture
def tmp_pool(tmp_path):
    _write(tmp_path, "stable", _series(_rng_months(1, 5, 1)))
    _write(tmp_path, "noisy", _series(_rng_months(2, 0.2, 30)))
    return tmp_path


def test_stable_ranks_above_noisy(tmp_pool):
    c, sk = load_candidates(tmp_pool)
    assert not sk
    rows = rank(c)
    assert [r["code"] for r in rows] == ["stable", "noisy"]
    assert rows[0]["score"] > rows[1]["score"]
    assert rows[0]["reason"] == "穩定度第 1"


def test_correlated_second_is_demoted(tmp_path):
    base = _rng_months(3, 3, 2)
    _write(tmp_path, "a", _series(base))
    _write(tmp_path, "a_clone", _series(base * 0.99 + 0.0))
    other = _rng_months(4, 1.0, 3)
    _write(tmp_path, "c", _series(other))
    c, _ = load_candidates(tmp_path)
    rows = rank(c)
    assert rows[0]["code"] in ("a", "a_clone")
    assert rows[1]["code"] == "c"
    assert rows[2]["max_corr_with_picked"] > 0.99
    assert "相關" in rows[2]["reason"] and "下調" in rows[2]["reason"]


def test_guard_rejects_2021_days(tmp_path):
    s = _series(_rng_months(1, 1, 1))
    s = pd.concat([s, pd.Series([5.0], index=[pd.Timestamp("2021-02-03")])])
    _write(tmp_path, "leak", s)
    with pytest.raises(ValueError):
        load_candidates(tmp_path)


def test_guard_rejects_late_end_exclusive(tmp_path):
    _write(tmp_path, "late", _series(_rng_months(1, 1, 1)), end="2021-06-01T00:00:00+00:00")
    with pytest.raises(ValueError):
        load_candidates(tmp_path)


def test_skipped_and_default_pool(tmp_path):
    _write(tmp_path, "ok", _series(_rng_months(1, 1, 1)))
    _write(tmp_path, "failed", _series(_rng_months(2, 1, 1)), passed=False)
    d = tmp_path / "strategies" / "noseries"
    d.mkdir()
    (d / "篩選記錄.json").write_text(json.dumps({"first_round_passed": True}), encoding="utf-8")
    c, sk = load_candidates(tmp_path)
    assert [x.code for x in c] == ["ok"] and sk[0]["code"] == "noseries"
    c2, _ = load_candidates(tmp_path, include_failed=True)
    assert len(c2) == 2


def test_before_excludes_future(tmp_pool):
    c, _ = load_candidates(tmp_pool)
    m = c[0].monthly
    before = pd.Timestamp("2018-01-01")
    a = metrics(m, before=before)
    m2 = m.copy()
    m2[m2.index >= before] = 999.0
    assert metrics(m2, before=before) == a
    assert a["months"] == 36


def test_insufficient_gets_none():
    short = _cand("short", [1.0] * 6 + [0.0] * 66)
    full = _cand("full", list(_rng_months(1, 2, 1)))
    ml = [metrics(short.monthly), metrics(full.monthly)]
    assert ml[0]["insufficient"] and not ml[1]["insufficient"]
    assert stability_score(ml)[0] is None
    assert stability_score(ml)[1] is not None
    assert rank([short, full])[-1]["score"] is None


def test_scale_free():
    v = _rng_months(7, 2, 3)
    others = [_cand("o1", list(_rng_months(8, 1, 3))), _cand("o2", list(_rng_months(9, 0.5, 5)))]
    r1 = {r["code"]: r for r in rank([_cand("x", list(v))] + others)}
    r2 = {r["code"]: r for r in rank([_cand("x", list(v * 100), "XAUUSD")] + others)}
    assert r1["x"]["score"] == pytest.approx(r2["x"]["score"])
    assert r1["x"]["rank"] == r2["x"]["rank"]


def test_nan_corr_when_few_overlap():
    a = _cand("a", [1.0] * 6 + [0.0] * 66)
    b = _cand("b", list(_rng_months(1, 1, 1)))
    cm = correlation_matrix([a, b])
    assert np.isnan(cm.loc["a", "b"])


def _wf_pool(n):
    return [_cand(f"s{i}", list(_rng_months(100 + i, 1 + i * 0.2, 3))) for i in range(n)]


def test_walk_forward_deterministic_and_too_few():
    pool = _wf_pool(8)
    a = walk_forward(pool, seed=5, random_draws=200)
    b = walk_forward(pool, seed=5, random_draws=200)
    assert a["ok"] and a == b
    assert set(a["methods"]) == {"top_k", "fixed", "equal_all", "random_k"}
    assert isinstance(a["verdict"], str)
    c = walk_forward(pool, seed=6, random_draws=200)
    assert c["methods"]["random_k"] != a["methods"]["random_k"]
    r = walk_forward(_wf_pool(3), k=3)
    assert r["ok"] is False and r["reason"]


def test_report_json_serialisable(tmp_pool):
    for i in range(4):
        _write(tmp_pool, f"x{i}", _series(_rng_months(50 + i, 1, 3)))
    rep = report(tmp_pool, include_failed=True, k=2)
    json.dumps(rep, ensure_ascii=False)
    assert rep["pool"] == "all_screened_research"
    assert any("研究模式" in w for w in rep["warnings"])
    assert rep["candidates"] == 6
