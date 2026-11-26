"""Contract tests for the shared NumPy indicator library."""
import ast
import math
from pathlib import Path

import numpy as np
import pytest

from fx import indicators as ind


def _same(actual, expected):
    np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-12, equal_nan=True)


def _windows(values, period, operation):
    result = [math.nan] * len(values)
    for end in range(period - 1, len(values)):
        window = values[end - period + 1:end + 1]
        if all(not math.isnan(float(value)) for value in window):
            result[end] = operation([float(value) for value in window])
    return result


def _smooth(values, period, alpha):
    result = [math.nan] * len(values)
    run = []
    previous = None
    for index, raw in enumerate(values):
        value = float(raw)
        if math.isnan(value):
            run = []
            previous = None
        elif previous is None:
            run.append(value)
            if len(run) == period:
                previous = sum(run) / period
                result[index] = previous
        else:
            previous = alpha * value + (1 - alpha) * previous
            result[index] = previous
    return result


def _true_range(high, low, close):
    result = [math.nan] * len(close)
    if close:
        result[0] = float(high[0]) - float(low[0])
    for index in range(1, len(close)):
        h, l, previous_close = float(high[index]), float(low[index]), float(close[index - 1])
        if not any(math.isnan(value) for value in (h, l, previous_close)):
            result[index] = max(h - l, abs(h - previous_close), abs(l - previous_close))
    return result


def _rsi(close, period):
    result = [math.nan] * len(close)
    gains = []
    losses = []
    avg_gain = avg_loss = None
    for index in range(1, len(close)):
        delta = float(close[index]) - float(close[index - 1])
        if math.isnan(delta):
            gains, losses = [], []
            avg_gain = avg_loss = None
            continue
        gain, loss = max(delta, 0.0), max(-delta, 0.0)
        if avg_gain is None:
            gains.append(gain)
            losses.append(loss)
            if len(gains) < period:
                continue
            avg_gain = sum(gains) / period
            avg_loss = sum(losses) / period
        else:
            avg_gain = (avg_gain * (period - 1) + gain) / period
            avg_loss = (avg_loss * (period - 1) + loss) / period
        if avg_gain == avg_loss == 0:
            result[index] = 50.0
        elif avg_loss == 0:
            result[index] = 100.0
        elif avg_gain == 0:
            result[index] = 0.0
        else:
            result[index] = 100 - 100 / (1 + avg_gain / avg_loss)
    return result


def _adx(high, low, close, period):
    size = len(close)
    result = [[math.nan] * size for _ in range(3)]
    tr = _true_range(high, low, close)
    transitions = []
    for index in range(1, size):
        up = float(high[index]) - float(high[index - 1])
        down = float(low[index - 1]) - float(low[index])
        plus = up if up > down and up > 0 else 0.0
        minus = down if down > up and down > 0 else 0.0
        if any(math.isnan(value) for value in (tr[index], up, down)):
            transitions.append(None)
        else:
            transitions.append((tr[index], plus, minus))

    tr_run = []
    dx_run = []
    av_tr = av_plus = av_minus = av_dx = None
    for index, sample in enumerate(transitions, start=1):
        if sample is None:
            tr_run, dx_run = [], []
            av_tr = av_plus = av_minus = av_dx = None
            continue
        tr_value, plus_value, minus_value = sample
        if av_tr is None:
            tr_run.append(sample)
            if len(tr_run) < period:
                continue
            av_tr = sum(item[0] for item in tr_run) / period
            av_plus = sum(item[1] for item in tr_run) / period
            av_minus = sum(item[2] for item in tr_run) / period
        else:
            av_tr = (av_tr * (period - 1) + tr_value) / period
            av_plus = (av_plus * (period - 1) + plus_value) / period
            av_minus = (av_minus * (period - 1) + minus_value) / period
        if av_tr == 0:
            plus_di = minus_di = 0.0
        else:
            plus_di = 100 * av_plus / av_tr
            minus_di = 100 * av_minus / av_tr
        result[1][index], result[2][index] = plus_di, minus_di
        denominator = plus_di + minus_di
        dx = 0.0 if denominator == 0 else 100 * abs(plus_di - minus_di) / denominator
        if av_dx is None:
            dx_run.append(dx)
            if len(dx_run) < period:
                continue
            av_dx = sum(dx_run) / period
        else:
            av_dx = (av_dx * (period - 1) + dx) / period
        result[0][index] = av_dx
    return result


def _extract_frozen(slug, names, extra=None):
    path = Path(__file__).parents[1] / "strategies" / slug / "strategy.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    namespace = {"np": np, "math": math, **(extra or {})}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


def test_hand_calculated_contract_for_every_indicator():
    values = [1.0, 2.0, 3.0, 4.0, 5.0]
    _same(ind.sma(values, 3), [math.nan, math.nan, 2, 3, 4])
    assert ind.atr([2, 4, 5], [0, 1, 2], [1, 3, 4], 2) == 3.0
    assert math.isnan(ind.atr([2, 4], [0, 1], [1, 3], 2))
    _same(ind.ema(values, 3), [math.nan, math.nan, 2, 3, 4])
    _same(ind.rma(values, 3), [math.nan, math.nan, 2, 8 / 3, 31 / 9])
    high, low, close = [2, 4, 5], [0, 1, 2], [1, 3, 4]
    _same(ind.true_range(high, low, close), [2, 3, 3])
    _same(ind.atr_series(high, low, close, 2, "wilder"), [math.nan, 2.5, 2.75])
    _same(ind.atr_series(high, low, close, 2, "sma"), [math.nan, math.nan, 3])
    _same(ind.rsi([1, 2, 3, 2, 2], 2), [math.nan, math.nan, 100, 50, 50])
    middle, upper, lower = ind.bollinger(values, 3)
    sigma = math.sqrt(2 / 3)
    _same(middle, [math.nan, math.nan, 2, 3, 4])
    _same(upper, [math.nan, math.nan, 2 + 2 * sigma, 3 + 2 * sigma, 4 + 2 * sigma])
    _same(lower, [math.nan, math.nan, 2 - 2 * sigma, 3 - 2 * sigma, 4 - 2 * sigma])
    _same(ind.donchian([3, 2, 5, 4], [1, 0, 2, 3], 2)[0], [math.nan, 3, 5, 5])
    _same(ind.donchian([3, 2, 5, 4], [1, 0, 2, 3], 2)[1], [math.nan, 0, 0, 2])
    line, signal, hist = ind.macd(values, fast=2, slow=3, signal=2)
    _same(line, [math.nan, math.nan, .5, .5, .5])
    _same(signal, [math.nan, math.nan, math.nan, .5, .5])
    _same(hist, [math.nan, math.nan, math.nan, 0, 0])
    adx, plus, minus = ind.adx([2, 3, 4, 5], [0, 1, 2, 3], [1, 2, 3, 4], 2)
    _same(plus, [math.nan, math.nan, 50, 50])
    _same(minus, [math.nan, math.nan, 0, 0])
    _same(adx, [math.nan, math.nan, math.nan, 100])


def test_fixed_seed_random_inputs_match_scalar_python_references():
    rng = np.random.default_rng(31827)
    for size in (0, 1, 2, 3, 17, 51):
        close = (1.2 + np.cumsum(rng.normal(0, .02, size))).tolist()
        high = (np.asarray(close) + rng.uniform(0, .03, size)).tolist()
        low = (np.asarray(close) - rng.uniform(0, .03, size)).tolist()
        values = rng.normal(size=size).tolist()
        period = 4
        sma = _windows(values, period, lambda window: sum(window) / period)
        _same(ind.sma(values, period), sma)
        _same(ind.ema(values, period), _smooth(values, period, 2 / (period + 1)))
        _same(ind.rma(values, period), _smooth(values, period, 1 / period))
        tr = _true_range(high, low, close)
        _same(ind.true_range(high, low, close), tr)
        _same(ind.atr_series(high, low, close, period), _smooth(tr, period, 1 / period))
        atr_sma = _windows(tr[1:], period, lambda window: sum(window) / period)
        expected_atr_sma = ([math.nan] + atr_sma) if size else []
        _same(ind.atr_series(high, low, close, period, "sma"), expected_atr_sma)
        _same(ind.rsi(close, period), _rsi(close, period))
        mean = _windows(values, period, lambda window: sum(window) / period)
        std = [math.nan] * size
        for end in range(period - 1, size):
            window = values[end - period + 1:end + 1]
            center = sum(window) / period
            std[end] = math.sqrt(sum((value - center) ** 2 for value in window) / period)
        middle, upper, lower = ind.bollinger(values, period)
        _same(middle, mean)
        _same(upper, [m + 2 * s if not math.isnan(m) else math.nan for m, s in zip(mean, std)])
        _same(lower, [m - 2 * s if not math.isnan(m) else math.nan for m, s in zip(mean, std)])
        expected_upper = _windows(high, period, max)
        expected_lower = _windows(low, period, min)
        got_upper, got_lower = ind.donchian(high, low, period)
        _same(got_upper, expected_upper)
        _same(got_lower, expected_lower)
        fast, slow, signal_period = 3, 2, 4
        fast_ema = _smooth(values, fast, 2 / (fast + 1))
        slow_ema = _smooth(values, slow, 2 / (slow + 1))
        line = [a - b if not math.isnan(a) and not math.isnan(b) else math.nan for a, b in zip(fast_ema, slow_ema)]
        signal = _smooth(line, signal_period, 2 / (signal_period + 1))
        hist = [a - b if not math.isnan(a) and not math.isnan(b) else math.nan for a, b in zip(line, signal)]
        got_line, got_signal, got_hist = ind.macd(values, fast, slow, signal_period)
        _same(got_line, line)
        _same(got_signal, signal)
        _same(got_hist, hist)
        got_adx = ind.adx(high, low, close, period)
        for actual, expected in zip(got_adx, _adx(high, low, close, period)):
            _same(actual, expected)

    close = np.cumsum(rng.normal(size=61)).tolist()
    high = (np.asarray(close) + rng.random(61)).tolist()
    low = (np.asarray(close) - rng.random(61)).tolist()
    for period in (1, 2, 8, 9, 14, 27):
        series = ind.atr_series(high, low, close, period, "sma")
        for end in (period, min(period + 1, 60), 31, 60):
            expected = ind.atr(high[:end + 1], low[:end + 1], close[:end + 1], period)
            actual = series[end]
            assert actual.tobytes() == np.float64(expected).tobytes()


def test_nan_resets_empty_short_n1_constant_and_flat_rsi_warning_free():
    values = [1.0, 2.0, 3.0, math.nan, 10.0, 12.0, 15.0]
    _same(ind.ema(values, 2), _smooth(values, 2, 2 / 3))
    _same(ind.rma(values, 2), _smooth(values, 2, .5))
    _same(ind.rsi(values, 2), _rsi(values, 2))
    _same(ind.ema([], 3), [])
    _same(ind.rma([1, 2], 3), [math.nan, math.nan])
    _same(ind.ema(values, 1), values)
    _same(ind.rma(values, 1), values)
    ranges = ind.true_range([3, 4, 5, 6], [1, 2, 3, 4], [2, 3, 4, 5])
    _same(ind.atr_series([3, 4, 5, 6], [1, 2, 3, 4], [2, 3, 4, 5], 1), ranges)
    _same(ind.bollinger([1, math.nan, 3, 4], 2)[0], [math.nan, math.nan, math.nan, 3.5])
    _same(ind.donchian([1, math.nan, 3, 4], [0, 1, math.nan, 2], 2)[0], [math.nan, math.nan, math.nan, 4])
    macd_values = values + [18.0]
    line, signal, hist = ind.macd(macd_values, 2, 3, 2)
    fast_ema = _smooth(macd_values, 2, 2 / 3)
    slow_ema = _smooth(macd_values, 3, .5)
    expected_line = [a - b if not math.isnan(a) and not math.isnan(b) else math.nan for a, b in zip(fast_ema, slow_ema)]
    expected_signal = _smooth(expected_line, 2, 2 / 3)
    expected_hist = [a - b if not math.isnan(a) and not math.isnan(b) else math.nan for a, b in zip(expected_line, expected_signal)]
    _same(line, expected_line)
    _same(signal, expected_signal)
    _same(hist, expected_hist)
    flat_adx = ind.adx([3] * 5, [3] * 5, [3] * 5, 1)
    _same(flat_adx[0], [math.nan, 0, 0, 0, 0])
    _same(flat_adx[1], [math.nan, 0, 0, 0, 0])
    _same(flat_adx[2], [math.nan, 0, 0, 0, 0])
    with np.errstate(all="raise"):
        _same(ind.rsi([4, 4, 4, 4], 2), [math.nan, math.nan, 50, 50])
    assert np.all(ind.rsi([10, 9, 8, 7, 6], 2)[2:] == 0.0)
    for scale in (1e-200, .1, 3.7, 1e200):
        assert np.all(ind.rsi(np.arange(10) * scale, 3)[3:] == 100.0)
    high, low, close = [2, 3, 4, 5, 6], [0, 1, 2, 3, 4], [1, 2, math.nan, 4, 5]
    _same(ind.true_range(high, low, close), [2, 2, 2, math.nan, 2])
    gap_high = [1, 2, math.nan, 4, 5, 6, 7]
    gap_low = [0, 1, 0, 3, 4, 5, 6]
    gap_close = [0, 1, 0, 3, 4, 5, 6]
    got = ind.adx(gap_high, gap_low, gap_close, 2)
    expected = _adx(gap_high, gap_low, gap_close, 2)
    for actual, reference in zip(got, expected):
        _same(actual, reference)
    rising_high = np.arange(8.0)
    rising_low = rising_high - 1
    up = ind.adx(rising_high, rising_low, rising_low, 2)
    assert up[1][2] == 50.0
    assert up[0][3] == 100.0


def test_frozen_strategy_function_cross_checks():
    high = np.array([2., 4., 3., 5., 4., 6., 5., 7., 6., 8.])
    low = np.array([1., 2., 1., 3., 2., 4., 3., 5., 4., 6.])
    close = np.array([1.5, 3., 2., 4., 3., 5., 4., 6., 5., 7.])
    frozen = _extract_frozen("yt_s6l3nz3ykww_dc14_i01", {"true_range", "wilder_atr", "wilder_adx"}, {"PERCENT": 100})
    _same(ind.true_range(high, low, close), frozen["true_range"](high, low, close))
    _same(ind.atr_series(high, low, close, 3)[-1], frozen["wilder_atr"](high, low, close, 3))
    frozen_adx = frozen["wilder_adx"](high, low, close, 2)
    _same(ind.adx(high, low, close, 2)[0][-1], frozen_adx)

    prices = np.array([2., 3., 2., 4., 5., 3., 4., 6., 5., 8.])
    bb_rsi = _extract_frozen("bb_revert", {"_wilder_rsi"}, {"RSI_SCALE": 100})["_wilder_rsi"]
    _same(ind.rsi(prices, 3), bb_rsi(prices, 3))
    # Equality is intentionally limited to finite non-flat data: frozen RSI maps zero loss to 100,
    # including flat windows, and its np.where turns NaN deltas into zero movement.
    assert ind.rsi(np.ones(5), 2)[-1] == 50.0  # frozen RSI returns 100 on a flat run

    ema_frozen = _extract_frozen("yt_macxr4jojjq_8023_i01", {"ema"})["ema"]
    finite = np.array([1.2, 1.8, .9, 3.1, 2.2, 4.8, 4.1, 5.3])
    _same(ind.ema(finite, 3), ema_frozen(finite, 3))
    # That implementation expects a finite uninterrupted prefix and does not reset across NaN gaps.

    # This frozen ATR takes a separately supplied previous close for its first TR.
    frozen_atr = _extract_frozen("yt_macxr4jojjq_8023_i01", {"wilder_atr"})["wilder_atr"]
    actual = frozen_atr(high, low, close, previous_close=close[0] - 10, period=3)
    ordinary = ind.atr_series(high, low, close, 3)
    assert actual[2] != ordinary[2]


@pytest.mark.parametrize("function,arguments", [
    (ind.ema, ([1, 2],)), (ind.rma, ([1, 2],)),
    (ind.atr_series, ([2, 3], [0, 1], [1, 2])), (ind.rsi, ([1, 2],)),
    (ind.adx, ([2, 3], [0, 1], [1, 2])), (ind.bollinger, ([1, 2],)),
    (ind.donchian, ([2, 3], [0, 1])),
])
@pytest.mark.parametrize("bad", [0, -1, 1.5, True, np.bool_(False), "3",
                                 np.timedelta64(3, "ns"), np.timedelta64(3, "D")])
def test_period_validation(function, arguments, bad):
    with pytest.raises(ValueError, match="正整數"):
        function(*arguments, bad)


@pytest.mark.parametrize("period", [np.int64(1), np.int32(2)])
def test_numpy_integer_periods_are_accepted(period):
    assert len(ind.ema([1, 2, 3], period)) == 3
    assert len(ind.rma([1, 2, 3], period)) == 3


@pytest.mark.parametrize("argument,bad", [("fast", 0), ("slow", True), ("signal", 1.5)])
def test_macd_named_period_validation(argument, bad):
    with pytest.raises(ValueError, match=argument):
        ind.macd([1, 2, 3], **{argument: bad})


def test_length_and_method_validation():
    with pytest.raises(ValueError, match="長度必須相同"):
        ind.true_range([1, 2], [0], [0, 1])
    with pytest.raises(ValueError, match="長度必須相同"):
        ind.atr_series([1, 2], [0], [0, 1], 1)
    with pytest.raises(ValueError, match="長度必須相同"):
        ind.adx([1, 2], [0], [0, 1], 1)
    with pytest.raises(ValueError, match="長度必須相同"):
        ind.donchian([1, 2], [0], 1)
    with pytest.raises(ValueError, match="一維"):
        ind.true_range([[1]], [[0]], [[0]])
    for method in ("other", None, 1):
        with pytest.raises(ValueError, match="method 必須"):
            ind.atr_series([1], [0], [0], 1, method=method)
