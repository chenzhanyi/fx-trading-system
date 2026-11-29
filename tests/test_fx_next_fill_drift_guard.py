"""防漂移守衛：fx_next_fill.FxNextEngine 複製了核心 _Engine 的 _decide／_close／_fill_pending 方法本體
（_fill_pending 經 super() 呼叫原方法）。核心這三個方法一改，相容後端就可能與核心悄悄分岔，所以把原始碼雜湊釘住。
"""
import hashlib
import inspect

import pytest

from fx.backtest.engine import _Engine

PINNED = {
    "_decide": "b1b16608b9bdee98ab6fe87ed049e50a938daebbb443b208a327ae95b956b48c",
    "_close": "da57f5170da573457a0934c4a53c86f486e1232164aab597e81fa5915a1a1569",
    "_fill_pending": "4ef4d272d17eea9c0b7523a434c83bc0063ca4a7fc6f160c4464b05737a3a4fd",
}


@pytest.mark.parametrize("name", sorted(PINNED))
def test_core_engine_methods_copied_by_fx_next_fill_are_pinned(name):
    actual = hashlib.sha256(inspect.getsource(getattr(_Engine, name)).encode("utf-8")).hexdigest()
    assert actual == PINNED[name], (
        f"核心引擎改了（_Engine.{name} 原始碼雜湊 {actual}），請同步 src/fx/external/fx_next_fill.py 並更新釘子"
        f"（tests/test_fx_next_fill_drift_guard.py 的 PINNED['{name}']）")


def test_fx_next_fill_overrides_the_pinned_methods():
    from fx.external.fx_next_fill import FxNextEngine
    for name in PINNED:
        assert name in FxNextEngine.__dict__, f"FxNextEngine 已不再覆寫 {name}；釘子應同步移除"
