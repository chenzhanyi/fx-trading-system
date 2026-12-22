"""高原中心選參與「可擴充參數」標記：純函數。"""
import itertools

import pytest

from fx.tuning.expand import expand_mark, qualifies
from fx.tuning.plateau import FIRST_BATCH_FAIL, SELECTED, normalize_axes, select_plateau_centre


def rows_1d(name, values, exps, n=50):
    return [{"params": {name: v}, "expectancy_pips": e, "n_trades": n} for v, e in zip(values, exps)]


def grid_rows(axes, fn, n=50):
    names = list(axes)
    out = []
    for combo in itertools.product(*(axes[k] for k in names)):
        p = dict(zip(names, combo))
        out.append({"params": p, "expectancy_pips": fn(p), "n_trades": n})
    return out


def point(result, **params):
    return next(p for p in result["points"] if p["params"] == params)


def test_single_axis_neighbours_and_edges():
    vals = [1, 2, 3, 4, 5, 6, 7]
    r = select_plateau_centre({"a": vals}, rows_1d("a", vals, [1, 1, 1, 1, 1, 1, 1]))
    assert [p["n_neighbours"] for p in r["points"]] == [2, 3, 4, 4, 4, 3, 2]
    assert r["status"] == SELECTED


def test_two_axis_chebyshev_radius_two():
    axes = {"a": [1, 2, 3, 4, 5], "b": [10, 20, 30, 40, 50]}
    r = select_plateau_centre(axes, grid_rows(axes, lambda p: 1.0))
    assert point(r, a=3, b=30)["n_neighbours"] == 24          # 5×5 − 自己
    assert point(r, a=1, b=10)["n_neighbours"] == 8           # 3×3 − 自己
    assert point(r, a=2, b=10)["n_neighbours"] == 11          # 4×3 − 自己


def test_axis_order_is_numeric_not_input_order():
    r = select_plateau_centre({"a": [5, 1, 3]}, rows_1d("a", [5, 1, 3], [1, 1, 1]))
    assert [p["params"]["a"] for p in r["points"]] == [1, 3, 5]


def test_picks_best_neighbourhood_mean_not_single_best_point():
    vals = list(range(1, 10))
    # 單點最高在 a=9 的孤峰（鄰居虧）；高原在 3–5
    exps = [0.5, 2.0, 3.0, 3.0, 3.0, 2.0, -5.0, -5.0, 50.0]
    r = select_plateau_centre({"a": vals}, rows_1d("a", vals, exps))
    assert r["status"] == SELECTED
    assert r["params"] == {"a": 4}
    assert not point(r, a=9)["eligible"]


def test_seventy_percent_boundary():
    # a=3 的鄰居 1,2,4,5；3/4=75% 合格。把 a=1、a=2 都設虧 ⟹ 2/4=50% 不合格
    vals = [1, 2, 3, 4, 5]
    r = select_plateau_centre({"a": vals}, rows_1d("a", vals, [-1, 1, 1, 1, 1]))
    assert point(r, a=3)["profitable_fraction"] == 0.75 and point(r, a=3)["eligible"]
    r = select_plateau_centre({"a": vals}, rows_1d("a", vals, [-1, -1, 1, 1, 1]))
    assert point(r, a=3)["profitable_fraction"] == 0.5 and not point(r, a=3)["eligible"]
    axes = {"a": [1, 2, 3, 4, 5], "b": [1, 2]}
    lose = {(1, 1), (1, 2), (2, 1)}
    r = select_plateau_centre(axes, grid_rows(axes, lambda p: -1.0 if (p["a"], p["b"]) in lose else 1.0))
    c = point(r, a=3, b=1)
    assert c["n_neighbours"] == 9 and c["n_profitable_neighbours"] == 6     # 6/9 < 70%
    assert not c["eligible"]
    c = point(r, a=4, b=1)
    assert c["n_neighbours"] == 7 and c["n_profitable_neighbours"] == 6     # 6/7 ≥ 70%
    assert c["eligible"]


def test_exact_seventy_percent_is_eligible():
    # 一軸 11 點、半徑 5 ⟹ 中心 10 個鄰居；3 個虧 ⟹ 7/10 = 70% 合格
    vals = list(range(11))
    exps = [-1, -1, -1] + [1] * 8
    r = select_plateau_centre({"a": vals}, rows_1d("a", vals, exps), radius=5)
    c = point(r, a=5)
    assert c["profitable_fraction"] == pytest.approx(0.7) and c["eligible"]


def test_low_trade_and_missing_points_count_as_not_profitable():
    vals = [1, 2, 3, 4, 5]
    rows = rows_1d("a", vals, [1, 1, 9, 1, 1])
    rows[2]["n_trades"] = 19                     # 中心筆數不足
    r = select_plateau_centre({"a": vals}, rows, min_trades=20)
    assert not point(r, a=3)["profitable"]
    assert point(r, a=3)["neighbourhood_mean_pips"] == pytest.approx(4 / 5)   # 樣本不足的正數不計
    del rows[2]                                   # 中心缺成績
    r = select_plateau_centre({"a": vals}, rows)
    assert point(r, a=3)["missing"] and not point(r, a=3)["eligible"]
    # 樣本不足的虧損照算
    rows = rows_1d("a", vals, [1, 1, 1, 1, -10])
    rows[4]["n_trades"] = 3
    r = select_plateau_centre({"a": vals}, rows)
    assert point(r, a=4)["neighbourhood_mean_pips"] == pytest.approx((1 + 1 + 1 - 10) / 4)


def test_no_eligible_point_fails_first_batch():
    vals = [1, 2, 3, 4, 5]
    r = select_plateau_centre({"a": vals}, rows_1d("a", vals, [1, -1, 1, -1, 1]))
    assert r["status"] == FIRST_BATCH_FAIL and r["params"] is None
    r = select_plateau_centre({"a": vals}, rows_1d("a", vals, [0, 0, 0, 0, 0]))   # 0 不算賺錢
    assert r["status"] == FIRST_BATCH_FAIL


def test_positive_legacy_metrics_after_depletion_are_never_eligible():
    from fx.operations.tune_batch import TuneBatchRunner
    from fx.tuning.plateau import select_fixed_baseline

    stop = {"balance": 0, "time": "2019-02-01T00:00:00+00:00", "trade_id": 1, "partial_exit": False}
    raw = [{"id": str(n), "params": {"a": n}, "baseline": n == 2, "status": "done",
            "summary": {"balance_depletion": stop} if n == 2 else {},
            "pips": {"n_trades": 50, "expectancy_pips": 100 if n == 2 else 1}} for n in (1, 2, 3)]
    cases = TuneBatchRunner._cases({"cases": raw})
    grid = select_plateau_centre({"a": [1, 2, 3]}, cases)
    centre = point(grid, a=2)
    assert centre["expectancy_pips"] == 100 and not centre["profitable"] and not centre["eligible"]
    assert centre["neighbourhood_mean_pips"] == pytest.approx(2 / 3)
    assert select_fixed_baseline([cases[1]])["status"] == FIRST_BATCH_FAIL


def test_single_point_grid_has_no_plateau_evidence():
    r = select_plateau_centre({"a": [3]}, rows_1d("a", [3], [5.0]))
    assert r["status"] == FIRST_BATCH_FAIL


def test_tie_breaks_closest_to_default_then_lexicographic():
    vals = [1, 2, 3, 4, 5, 6, 7, 8, 9]
    flat = rows_1d("a", vals, [1.0] * 9)
    # 全平：鄰域平均只受鄰居數影響（都是 1.0），全部並列 ⟹ 離預設最近
    r = select_plateau_centre({"a": vals}, flat, default={"a": 6})
    assert r["params"] == {"a": 6}
    # 預設不在網格上、與兩點等距 ⟹ 索引小者
    r = select_plateau_centre({"a": vals}, flat, default={"a": 4.5})
    assert r["params"] == {"a": 4}
    # 沒給預設 ⟹ 字典序最小
    r = select_plateau_centre({"a": vals}, flat)
    assert r["params"] == {"a": 1}
    # 結果確定
    assert r == select_plateau_centre({"a": vals}, list(reversed(flat)))


def test_off_grid_baseline_is_ignored_and_extra_params_allowed():
    vals = [10, 20, 30]
    rows = [{"params": {"a": v, "b": 7}, "expectancy_pips": 1.0, "n_trades": 30} for v in vals]
    rows.append({"params": {"a": 15, "b": 7}, "expectancy_pips": -100.0, "n_trades": 30})   # 網格外的基準
    r = select_plateau_centre({"a": vals}, rows)
    assert r["status"] == SELECTED and len(r["points"]) == 3


def test_rejects_categorical_duplicates_and_conflicting_rows():
    with pytest.raises(ValueError, match="類別型"):
        normalize_axes({"use_trail": [True, False]})
    with pytest.raises(ValueError, match="類別型"):
        normalize_axes({"mode": ["a", "b"]})
    with pytest.raises(ValueError, match="重複"):
        normalize_axes({"a": [1, 1.0]})
    with pytest.raises(ValueError, match="兩份成績"):
        select_plateau_centre({"a": [1, 2]}, rows_1d("a", [1, 1], [1, 1]))
    with pytest.raises(ValueError, match="缺少"):
        select_plateau_centre({"a": [1, 2], "b": [1, 2]}, rows_1d("a", [1, 2], [1, 1]))


# ── 可擴充參數 ──────────────────────────────────────────
def base(e, n=50):
    return {"expectancy_pips": e, "n_trades": n}


def test_expand_positive_baseline_needs_twenty_percent():
    assert qualifies(base(1.2), base(1.0))
    assert not qualifies(base(1.19), base(1.0))
    out = expand_mark(base(1.0), {"x": [{"value": 1, **base(1.1)}, {"value": 2, **base(1.25)}],
                                  "y": [{"value": 5, **base(1.19)}]})
    assert out["expandable"] and out["params"] == ["x"]
    assert out["detail"]["x"]["qualifying_values"] == [2]


def test_expand_zero_negative_or_missing_baseline_needs_positive_point():
    for b in (base(0.0), base(-3.0), None, base(None, 0), base(5.0, 3)):
        assert qualifies(base(0.01), b)
        assert not qualifies(base(0.0), b)
        assert not qualifies(base(-1.0), b)


def test_expand_ignores_low_trade_points_and_the_default_value():
    assert not qualifies(base(9.0, 19), base(1.0))
    out = expand_mark(base(1.0), {"x": [{"value": 3, **base(9.0)}]}, defaults={"x": 3})
    assert not out["expandable"]


def test_three_level_axes_use_radius_one_so_better_region_wins():
    """2026-11-23：3 檔軸若用 ±2，整個網格互為鄰居、恆選預設值；自適應半徑後較好的區域要能勝出。"""
    import itertools
    from fx.tuning.plateau import select_plateau_centre
    axes = {"a": [1, 2, 3], "b": [10, 20, 30], "c": [0.5, 1.0, 1.5]}
    cases = [{"params": {"a": a, "b": b, "c": c}, "expectancy_pips": 2.0 if a == 3 else 1.0, "n_trades": 100}
             for a, b, c in itertools.product(*axes.values())]
    r = select_plateau_centre(axes, cases, default={"a": 1, "b": 10, "c": 0.5})
    assert r["status"] == "selected" and r["params"]["a"] == 3
    assert r["rules"]["axis_radius"] == {"a": 1, "b": 1, "c": 1}
    five = {"a": [1, 2, 3, 4, 5]}
    r5 = select_plateau_centre(five, [{"params": {"a": v}, "expectancy_pips": 1.0, "n_trades": 50} for v in five["a"]],
                               default={"a": 3})
    assert r5["rules"]["axis_radius"] == {"a": 2}


def test_fixed_baseline_uses_the_same_profitable_rule_without_neighbours():
    from fx.tuning.plateau import select_fixed_baseline, select_registered

    base = {"params": {"x": 1}, "baseline": True, "expectancy_pips": 1.2, "n_trades": 30}
    r = select_registered({}, [base])
    assert r["status"] == SELECTED and r["params"] == {} and r["centre"]["eligible"]
    assert r["rules"]["fixed_baseline"] and r["points"][0]["n_neighbours"] == 0
    for bad in ({"n_trades": 19}, {"expectancy_pips": 0}, {"expectancy_pips": None, "n_trades": 0}):
        r = select_fixed_baseline([{**base, **bad}])
        assert r["status"] == FIRST_BATCH_FAIL and r["params"] is None and r["centre"] is None
    assert select_fixed_baseline([])["status"] == FIRST_BATCH_FAIL
    with pytest.raises(ValueError, match="基準"):
        select_fixed_baseline([base, {**base, "baseline": False}])
    with pytest.raises(ValueError):
        select_plateau_centre({}, [base])   # 高原中心本身仍要求至少一個搜尋軸
    assert select_registered({"a": [1, 2, 3]}, rows_1d("a", [1, 2, 3], [1, 1, 1]))["status"] == SELECTED
