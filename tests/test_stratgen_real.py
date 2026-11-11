"""示例策略 ma_cross_demo 與內置 ma_cross 在真實數據（EURUSD 2019 上半年，調參段）上的對照。慢測試。

結論（2026-11-11 實測，取整修正為「浮點噪聲內的一半也進位」之後）：取整關掉時逐筆逐欄相同；
開著取整時，12300 根判定 K 線裡有 94 根的交叉信號不同，全部是「按 5 位小數取整後快慢線相等」造成的
（交叉被推遲一根或取消），成交 376 筆 對 375 筆，其中 55 / 54 筆不同（後續持倉被連帶錯開）。
（修正前是 103 根、376 對 372、57 / 53。）按規則單要求保留取整，不為一致而去掉。
"""
import numpy as np
import pytest

from fx.backtest import run_backtest
from fx.backtest.strategy import Context, round_to_digits
from fx.data.resample import resample
from fx.indicators import sma
from fx.strategies.ma_cross import MACross

from stratgen_util import DEMO

pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def rs():
    from fx.data import config, store
    if not (store.m1_dir(config.data_dir(), "EURUSD") / "2019.parquet").exists():
        pytest.skip("沒有 EURUSD 2019 真實數據")
    from fx.stratgen.verify import prepare
    return prepare(DEMO)


def test_identical_without_rounding(rs, monkeypatch):
    monkeypatch.setattr(Context, "round_price", lambda self, x: float(x))
    a = run_backtest(rs.m1, MACross(), **rs.kwargs).trades
    b = run_backtest(rs.m1, rs.cls(), **rs.kwargs).trades
    assert len(a) > 300
    strip = lambda ts: [{k: v for k, v in t.items() if k not in ("indicators", "exit_indicators")} for t in ts]  # noqa: E731
    assert strip(a) == strip(b)                    # 指標快照示例多帶了前一根和取整值，其餘逐欄相同
    keys = ("fast", "slow", "atr", "close")
    assert all({k: x["indicators"][k] for k in keys} == {k: y["indicators"][k] for k in keys} for x, y in zip(a, b))


def test_rounding_differences_are_all_ties(rs):
    b = resample(rs.m1, "M15")
    c = ((b.bid_close + b.ask_close) / 2).to_numpy()
    f, s = sma(c, 10), sma(c, 30)
    idx = [i for i in np.where((b.close_time > rs.start).to_numpy())[0] if i >= 31]
    diff = 0
    for i in idx:
        up0 = (f[i - 1] - s[i - 1]) <= 0 < (f[i] - s[i])
        dn0 = (f[i - 1] - s[i - 1]) >= 0 > (f[i] - s[i])
        fr, sr = round_to_digits(f[i], 5), round_to_digits(s[i], 5)
        fp, sp = round_to_digits(f[i - 1], 5), round_to_digits(s[i - 1], 5)
        if (up0, dn0) != (fr > sr and fp <= sp, fr < sr and fp >= sp):
            diff += 1
            assert fr == sr or fp == sp, b.close_time.iloc[i]
    a = run_backtest(rs.m1, MACross(), **rs.kwargs).trades
    d = run_backtest(rs.m1, rs.cls(), **rs.kwargs).trades
    key = lambda t: (t["direction"], t["signal_time"], t["entry_price"], t["exit_time"], t["exit_price"])  # noqa: E731
    only_a = {key(t) for t in a} - {key(t) for t in d}
    only_d = {key(t) for t in d} - {key(t) for t in a}
    print(f"信號不同的判定 K 線 {diff}/{len(idx)}；成交 {len(a)} 對 {len(d)}，不同 {len(only_a)}/{len(only_d)}")
    assert diff > 0 and len(only_a) < len(a) / 4
