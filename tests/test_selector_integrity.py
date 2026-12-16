"""唯讀穩定度研究的品種、調參時間與三組對照驗收，僅使用合成篩選記錄。"""
import json

import numpy as np
import pandas as pd
import pytest

from fx.selector.stability import correlation_matrix, load_candidates, rank, render, report, walk_forward
from test_selector_stability import _cand, _rng_months, _series, _wf_pool, _write


def _record(root, directory, **fields):
    rec = {"code": directory, "name": directory, "symbol": "EURUSD", "first_round_passed": True,
           "correlation_series": {"start": "2015-01-01", "end_exclusive": "2015-02-01",
                                  "daily": {"2015-01-15": 0.0}}}
    rec.update(fields)
    path = root / "strategies" / directory / "篩選記錄.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")


def test_symbol_counts_and_historical_version(tmp_path):
    """清單包含零通過的品種，計數隨池變動，排名與矩陣只包含選定品種。"""
    _record(tmp_path, "eur")
    _record(tmp_path, "gold", symbol="XAUUSD", first_round_passed=False, version=4)
    empty = report(tmp_path, symbol="XAUUSD")
    assert empty["symbols"] == ["EURUSD", "XAUUSD"]
    assert empty["symbol_counts"] == {"EURUSD": 1, "XAUUSD": 0}
    assert empty["candidates"] == 0 and empty["ranking"] == []
    assert empty["correlation"] == {"codes": [], "matrix": []}
    assert empty["walk_forward"]["ok"] is False
    gold = report(tmp_path, include_failed=True, symbol="xauusd")
    assert gold["symbol"] == "XAUUSD"
    assert gold["symbol_counts"] == {"EURUSD": 1, "XAUUSD": 1}
    assert [(r["code"], r["version"]) for r in gold["ranking"]] == [("gold", 4)]
    assert gold["correlation"]["codes"] == ["gold"]
    combined = report(tmp_path, include_failed=True)
    assert combined["symbol"] is None
    assert {r["code"]: r["version"] for r in combined["ranking"]} == {"eur": None, "gold": 4}
    assert any("選樣偏差" in warning for warning in combined["warnings"])
    json.dumps(combined, allow_nan=False)


@pytest.mark.parametrize("include_failed", [False, True])
def test_identity_and_boolean_must_match(tmp_path, include_failed):
    """字串或整數偽裝的布林及冒用其他資料夾代號的記錄都須揭露。"""
    _record(tmp_path, "ok")
    _record(tmp_path, "false_string", first_round_passed="false")
    _record(tmp_path, "one", first_round_passed=1)
    _record(tmp_path, "forged", code="ok")
    rep = report(tmp_path, include_failed=include_failed)
    assert [r["code"] for r in rep["ranking"]] == ["ok"]
    skipped = {s["code"]: s["reason"] for s in rep["skipped"]}
    assert "布林" in skipped["one"] and "布林" in skipped["false_string"]
    assert "代號" in skipped["forged"]
    assert rep["symbol_counts"] == {"EURUSD": 1}


@pytest.mark.parametrize(("start", "end", "daily"), [
    ("2014-12-31", "2015-02-01", {"2015-01-10": 0.0}),
    ("2015-02-01", "2015-02-01", {"2015-02-01": 0.0}),
    ("2015-02-01", "2015-03-01", {"2015-02-01T01:00:00+02:00": 0.0}),
    ("2015-02-01", "2015-03-01", {"2015-03-01": 0.0}),
    ("2015-02-01", "2015-03-01", {"2015-02-03": float("inf")}),
    ("2015-02-01", "2015-03-01", {"2015-02-03": 1e308, "2015-02-04": 1e308}),
    ("2015-02-01", "2015-03-01", {"2015-02-03": 1.0, "2015-02-03T12:00:00Z": 2.0}),
])
def test_daily_window_and_finiteness(tmp_path, start, end, daily):
    """包含零損益日也須逐筆檢查 UTC 日期、半開區間及加總後的有限性。"""
    _record(tmp_path, "bad", correlation_series={"start": start, "end_exclusive": end, "daily": daily})
    with pytest.raises(ValueError, match="bad"):
        load_candidates(tmp_path)


def test_declared_tune_limits_series(tmp_path):
    """序列宣告本身也須完全在記錄的調參段之內。"""
    _record(tmp_path, "mismatch", ranges={"tune": ["2015-01-10", "2015-02-01"]})
    with pytest.raises(ValueError, match="ranges.tune"):
        load_candidates(tmp_path)


def test_missing_month_differs_from_zero_and_stops_training(tmp_path):
    """排除不完整的首尾月份，保留明確零值，指出宣告區間內的整月缺失。"""
    _record(tmp_path, "gap", correlation_series={"start": "2015-01-02", "end_exclusive": "2015-05-30",
            "daily": {"2015-01-15": 5.0, "2015-02-15": 0.0, "2015-04-15": 4.0, "2015-05-15": 8.0}})
    cands, _ = load_candidates(tmp_path)
    m = cands[0].monthly
    assert m.index.month.tolist() == [2, 3, 4]
    assert m.iloc[0] == 0 and pd.isna(m.iloc[1]) and m.iloc[2] == 4
    row = rank(cands)[0]
    assert row["rank"] is None and row["metrics"]["active_months"] == 1
    assert "缺少 1 個月" in row["reason"]
    wf = walk_forward(_wf_pool(4) + cands)
    assert wf["ok"] is False and "年初 gap" in wf["reason"]


def test_fixed_members_and_three_baselines(tmp_path):
    """四個方法共用測試年，固定 k 保持首年成員，勝數以逐年嚴格大於計。"""
    for i in range(5):
        _write(tmp_path, f"s{i}", _series(_rng_months(i, i + 0.1, 4)))
    rep = report(tmp_path, include_failed=True, k=2, symbol="EURUSD")
    wf = rep["walk_forward"]
    assert wf["ok"]
    methods, summary = wf["methods"], wf["summary"]
    fixed = methods["top_k"]["2017"]["codes"]
    assert len(fixed) == 2 and wf["fixed_codes"] == fixed
    for y in methods["top_k"]:
        assert methods["fixed"][y]["codes"] == fixed
        assert len(methods["top_k"][y]["codes"]) == 2
    for name, key, count in (
            ("fixed", "mean_return", "top_k_beats_fixed_years"),
            ("equal_all", "mean_return", "top_k_beats_equal_all_years"),
            ("random_k", "median_return", "top_k_beats_random_median_years")):
        wins = sum(row["mean_return"] > methods[name][y][key] for y, row in methods["top_k"].items())
        assert summary[count] == wins
    for key in ("mean_return", "median_return"):
        assert summary["random_k"][key] == pytest.approx(np.mean([r[key] for r in methods["random_k"].values()]))
    text = render(rep)
    assert all(label in wf["verdict"] for label in ("固定", "全體等權", "隨機中位數"))
    assert "品種 EURUSD" in text and "年度中位數平均" in text and wf["verdict"] in text


@pytest.mark.parametrize("damage", ["缺月", "重複月份", "日期錯位", "非有限"])
def test_incomplete_fixed_member_invalidates_comparison(damage):
    """固定組少一份有效成績時，不能以剩下的成員或縮短的年份驗收。"""
    pool = _wf_pool(5)
    first = walk_forward(pool, k=2, years=[2017], random_draws=8)
    member = next(c for c in pool if c.code == first["fixed_codes"][0])
    june = pd.Timestamp("2018-06-30")
    if damage == "缺月":
        member.monthly = member.monthly.drop(june)
    elif damage == "重複月份":
        member.monthly = member.monthly.rename(index={june: pd.Timestamp("2018-05-31")})
    elif damage == "日期錯位":
        member.monthly = member.monthly.rename(index={june: pd.Timestamp("2018-06-29")})
    else:
        member.monthly.loc[june] = np.inf
    res = walk_forward(pool, k=2, years=[2017, 2018], random_draws=8)
    assert res["ok"] is False and member.code in res["reason"] and "summary" not in res


def test_forward_uses_pre_year_selection_and_scale():
    """當年損益變動只影響當年成績，策略名單與標準化尺度仍凍結在年初。"""
    pool = _wf_pool(6)
    kwargs = {"k": 2, "years": [2017], "random_draws": 10}
    before = walk_forward(pool, **kwargs)["methods"]["top_k"]["2017"]
    expected = []
    for c in pool:
        test = c.monthly.index.year == 2017
        c.monthly.loc[test] = np.arange(12) * (1 + int(c.code[1:]))
        if c.code in before["codes"]:
            expected.append(c.monthly[test].to_numpy() / c.monthly[c.monthly.index.year < 2017].std())
        c.monthly.loc[c.monthly.index.year > 2017] = np.nan
    after = walk_forward(pool, **kwargs)["methods"]["top_k"]["2017"]
    assert before["codes"] == after["codes"]
    assert after["mean_return"] == pytest.approx(np.mean(expected))


@pytest.mark.parametrize("years", [[], [2018, 2017], [2017, 2017], [2021]])
def test_forward_years_are_ordered_and_in_tune(years):
    assert walk_forward(_wf_pool(4), years=years)["ok"] is False


def test_matrix_matches_pairwise_pearson_with_zero_and_missing_months():
    """以逐對交集重算，確認成對缺月、非零重疊門檻及常數序列的處理一致。"""
    pool = _wf_pool(4) + [_cand("constant", np.ones(72))]
    pool[0].monthly.iloc[5:20] = 0
    pool[1].monthly = pool[1].monthly.drop(pool[1].monthly.index[::3])
    pool[2].monthly.iloc[9:] = 0
    before = pd.Timestamp("2018-01-01")
    cm = correlation_matrix(pool, before=before)
    for a in pool:
        for b in pool:
            pair = pd.concat([a.monthly, b.monthly], axis=1, sort=True).dropna()
            pair = pair[pair.index < before]
            if (pair.ne(0).all(axis=1).sum() < 12 or pair.std(ddof=1).eq(0).any()):
                assert np.isnan(cm.at[a.code, b.code])
            else:
                assert cm.at[a.code, b.code] == pytest.approx(np.corrcoef(pair.to_numpy().T)[0, 1], abs=1e-12)
