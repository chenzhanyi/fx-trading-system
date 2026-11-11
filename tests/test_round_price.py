"""ctx.round_price / round_to_digits：恰好一半（含浮點噪聲）進位，與 Decimal 精確計算一致。"""
from decimal import ROUND_HALF_UP, Decimal

import numpy as np
import pytest

from fx.backtest.strategy import round_to_digits
from fx.indicators import sma


def test_case_from_sample_trade_340():
    # ma_cross_demo v2 抽查第 3 筆：快線真值 1.127905，浮點值略小
    assert 1.1279049999999984 < 1.127905
    assert round_to_digits(1.1279049999999984, 5) == 1.12791
    assert round_to_digits(1.127905, 5) == 1.12791
    assert round_to_digits(1.1278989999999984, 5) == 1.1279


@pytest.mark.parametrize("x,d,want", [
    (1.123454999, 5, 1.12345), (1.123455, 5, 1.12346), (2.675, 2, 2.68), (1903.4565, 3, 1903.457),
    (-0.000005, 5, -0.00001), (-0.0000049, 5, 0.0), (0.0, 5, 0.0), (1.1, 5, 1.1),
])
def test_basic_and_negative_away_from_zero(x, d, want):
    assert round_to_digits(x, d) == want


def _exact(vals_str, d):
    tot = sum(Decimal(v) for v in vals_str) / len(vals_str)
    return float(tot.quantize(Decimal(1).scaleb(-d), rounding=ROUND_HALF_UP))


@pytest.mark.parametrize("d", [5, 3])
def test_random_averages_landing_on_half(d):
    """n 個 d+1 位小數的平均恰好落在「一半」：先算出精確答案，再比對浮點均線（sma 的累加算法）取整後的結果。"""
    rng = np.random.default_rng(7)
    hits = 0
    for _ in range(3000):
        n = int(rng.choice([2, 4, 5, 8, 10, 20, 25, 40]))
        base = 1.1 if d == 5 else 1900.0
        ints = rng.integers(0, 50000, n)
        # 調最後一個數，使總和 ≡ 5 × n（以 10^-(d+1) 為單位，模 10n）⟹ 平均恰好是 x.xxxxx5
        unit = 10 ** (d + 1)
        k0 = int(round(base * unit))
        total = int(ints.sum()) + n * k0
        target_mod = 5 * n
        ints[-1] += (target_mod - total) % (10 * n)
        vals = [(k0 + int(v)) / unit for v in ints]
        strs = [f"{(k0 + int(v)) / unit:.{d + 1}f}" for v in ints]
        exact = _exact(strs, d)
        mean = sum(Decimal(s) for s in strs) / n
        assert mean.as_tuple().digits[-1] == 5 or mean == mean.quantize(Decimal(1).scaleb(-d))
        prices = np.array(vals)
        got = round_to_digits(sma(np.concatenate([rng.random(7) + base, prices]), n)[-1], d)
        assert got == exact, (strs, got, exact)
        hits += 1
    assert hits == 3000


def test_random_generic_values_match_decimal():
    rng = np.random.default_rng(3)
    for _ in range(5000):
        strs = [f"{x:.6f}" for x in 1.0 + rng.random(int(rng.integers(1, 40)))]
        exact = _exact(strs, 5)
        got = round_to_digits(float(np.mean([float(s) for s in strs])), 5)
        assert got == exact, (strs, got, exact)
