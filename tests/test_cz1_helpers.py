"""strategies/cz1/strategy.py 的輔助函數：用手工構造的小數據對照規則單逐步算。"""
from pathlib import Path

import numpy as np
import pytest

from fx.strategies.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
cz1 = load_module(ROOT / "strategies" / "cz1")


def rnd5(x):
    return round(float(x), 5)


# ── D2 結構點 ──────────────────────────────────────────────

def test_swing_points_walkthrough():
    # 門檻 3；逐根按 D2 手算（見規則單 D2）：
    # i=1 候選低(0,4)，7−4=3 不低於 3 ⟹ 低點(0,4)，狀態上行，重設到 1
    # i=2 候選低換成 2；候選高(1,7)−4=3 ⟹ 高點(1,7)，狀態下行，重設到 2
    # i=3、4 候選低換成 3、4，但根號不小於 i
    # i=5 5−1=4 ⟹ 低點(4,1)；i=6 候選高換成 6；i=7 8−4=4 ⟹ 高點(6,8)
    hi = [5, 7, 6, 4, 3, 5, 8, 6]
    lo = [4, 5, 4, 2, 1, 3, 6, 4]
    assert cz1.swing_points(hi, lo, 3, rnd5) == [("L", 0, 4), ("H", 1, 7), ("L", 4, 1), ("H", 6, 8)]


def test_swing_points_high_first_on_same_bar():
    # 第 2 根同時滿足高點與低點的確認距離：只認高點（先判高點）
    assert cz1.swing_points([9, 8], [1, 2], 3, rnd5) == [("H", 0, 9)]


def test_swing_points_unconfirmed_tail_and_threshold_exclusive():
    # 走了 2.99 不夠 3：不確認；最後仍在延伸的候選不算
    assert cz1.swing_points([5, 5.5, 6], [4, 4.5, 3.01], 3, rnd5) == []
    assert cz1.swing_points([], [], 3, rnd5) == []


def test_swing_points_rounds_difference():
    # 差值浮點是 0.0009999999999998899，取整後 0.001 不低於門檻 0.001
    hi = [1.20010, 1.20000]
    lo = [1.20000, 1.19910]
    assert hi[0] - lo[1] < 0.001
    assert cz1.swing_points(hi, lo, 0.001, rnd5) == [("H", 0, 1.2001)]


# ── X7 RSI 比值 ────────────────────────────────────────────

def test_rsi_q_wilder():
    # 差：+1、−1、+2；n=2 ⟹ 第一個平均落在下標 2：漲 (1+0)/2，跌 (0+1)/2 ⟹ Q=0.5
    # 下標 3：漲 (0.5×1+2)/2=1.25，跌 (0.5×1+0)/2=0.25 ⟹ Q=1.25/1.5
    q = cz1.rsi_q([1.0, 2.0, 1.0, 3.0], 2)
    assert q[0] is None and q[1] is None
    assert q[2] == pytest.approx(0.5)
    assert q[3] == pytest.approx(1.25 / 1.5)


def test_rsi_q_flat_and_short():
    assert cz1.rsi_q([1.0, 1.0, 1.0], 2)[2] == 1.0          # 漲跌平均都為 0 ⟹ Q 記為 1
    assert cz1.rsi_q([1.0, 2.0], 2) == [None, None]         # 不足 n+1 根算不出來


# ── X4 反轉形態 ────────────────────────────────────────────

def test_bearish_engulfing():
    c3 = (1.0, 1.0, 1.0, 1.0)
    c2 = (1.0, 1.2, 0.9, 1.1)          # 陽線
    c1 = (1.15, 1.2, 0.9, 0.95)        # 陰線，收低於 c2 開、開高於 c2 收
    names, _ = cz1.reversal_patterns(c3, c2, c1, True, 2.0, 0.3, rnd5)
    assert "看跌吞沒" in names
    c1_eq = (1.15, 1.2, 0.9, 1.0)      # 收盤等於 c2 開盤：不含相等
    assert "看跌吞沒" not in cz1.reversal_patterns(c3, c2, c1_eq, True, 2.0, 0.3, rnd5)[0]


def test_shooting_star_inclusive_shadow():
    c = (1.0, 1.0, 1.0, 1.0)
    c1 = (1.0, 1.02, 0.99, 0.99)       # 實體 0.01，上影 0.02 = 2 × 實體（含相等），下影 0
    names, info = cz1.reversal_patterns(c, c, c1, True, 2.0, 0.3, rnd5)
    assert "流星" in names
    assert info["c1_upper_r"] == info["shadow_need_r"] == 0.02
    doji = (1.0, 1.02, 1.0, 1.0)       # 實體 0：不算
    assert "流星" not in cz1.reversal_patterns(c, c, doji, True, 2.0, 0.3, rnd5)[0]


def test_hammer():
    c = (1.0, 1.0, 1.0, 1.0)
    c1 = (1.0, 1.01, 0.97, 1.01)       # 實體 0.01，下影 0.03，上影 0
    assert "錘子" in cz1.reversal_patterns(c, c, c1, False, 2.0, 0.3, rnd5)[0]


def test_morning_star_midpoint_rounded_strict():
    c3 = (1.10001, 1.1, 1.0, 1.0)      # 陰線，實體 0.10001；(開+收)/2 = 1.050005 取整 1.05001
    c2 = (1.0, 1.0, 0.98, 0.99)        # 實體 0.01 < 0.3 × 0.10001 取整 0.03
    up = (1.0, 1.06, 1.0, 1.05002)
    eq = (1.0, 1.06, 1.0, 1.05001)     # 等於取整後的中點：不含相等
    assert "早晨之星" in cz1.reversal_patterns(c3, c2, up, False, 2.0, 0.3, rnd5)[0]
    names, info = cz1.reversal_patterns(c3, c2, eq, False, 2.0, 0.3, rnd5)
    assert info["c3_mid_r"] == 1.05001
    assert "早晨之星" not in names


def test_evening_star():
    c3 = (1.0, 1.1, 1.0, 1.1)          # 陽線，實體 0.1
    c2 = (1.1, 1.12, 1.1, 1.11)        # 實體 0.01
    c1 = (1.1, 1.1, 1.0, 1.04)         # 陰線，收低於 1.05
    assert "黃昏之星" in cz1.reversal_patterns(c3, c2, c1, True, 2.0, 0.3, rnd5)[0]


# ── F7 連勝連敗 ────────────────────────────────────────────

@pytest.mark.parametrize("res,want", [([], (0, 0)), ([5.0], (1, 0)), ([1.0, -1.0, -2.0], (0, 2)),
                                      ([-1.0, 2.0, 3.0], (2, 0)), ([2.0, -1.0], (0, 1))])
def test_streaks(res, want):
    assert cz1.streaks(res) == want


# ── D3 均線方向 ────────────────────────────────────────────

def test_ma_direction():
    up = np.linspace(1.0, 1.1, 60)
    d, snap = cz1.ma_direction(up, 15, 50, 3, rnd5, "h1")
    assert d == 1 and snap["h1_close_r"] > snap["h1_fast_r"] > snap["h1_slow_r"]
    assert cz1.ma_direction(up[::-1].copy(), 15, 50, 3, rnd5, "h1")[0] == -1
    assert cz1.ma_direction(np.full(60, 1.1), 15, 50, 3, rnd5, "h1")[0] == 0
    assert cz1.ma_direction(up[:51], 15, 50, 3, rnd5, "h1")[0] == 0      # 不足 ma_slow + dir_confirm − 1 根
    assert cz1.ma_direction(up[:52], 15, 50, 3, rnd5, "h1")[0] == 1


def test_params_range_checked():
    cz1.Strategy(h1_lookback=50)
    with pytest.raises(ValueError):
        cz1.Strategy(h1_lookback=241)
    with pytest.raises(ValueError):
        cz1.Strategy(rr_base=1.3)
