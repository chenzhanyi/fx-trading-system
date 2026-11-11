"""保留段守衛下沉到 run_backtest：直接調引擎、截斷測試、命令行都走同一道守衛。"""
import pandas as pd
import pytest

from fx import cli
from fx.backtest import HoldoutError, HoldoutPass, run_backtest
from fx.backtest.truncation import check_truncation
from fx.data import config
from fx.strategies.ma_cross import MACross

from conftest import SPEC, SYNTH_SEGMENTS, random_walk_m1

REAL = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
        "holdout": ["2024-01-01", None]}
U = lambda s: pd.Timestamp(s, tz="UTC")  # noqa: E731


def test_direct_engine_call_refused_with_default_segments():
    m1 = random_walk_m1(start="2024-03-04", days=3)
    with pytest.raises(HoldoutError, match="保留段"):
        run_backtest(m1, MACross(fast=3, slow=8), symbol="X", spec=SPEC, timeframe="M15")


def test_refused_when_only_tail_touches_holdout():
    m1 = random_walk_m1(start="2023-12-27", days=8)
    with pytest.raises(HoldoutError):
        run_backtest(m1, MACross(fast=3, slow=8), symbol="X", spec=SPEC, timeframe="M15", segments=REAL)
    # 終點恰好在保留段起點（右開）：不觸及
    run_backtest(m1, MACross(fast=3, slow=8), symbol="X", spec=SPEC, timeframe="M15", segments=REAL,
                 end=U("2024-01-01"))


def test_warmup_only_before_start_is_judged_by_start():
    m1 = random_walk_m1(start="2023-12-20", days=4)
    run_backtest(m1, MACross(fast=3, slow=8), symbol="X", spec=SPEC, timeframe="M15", segments=REAL,
                 start=U("2023-12-21"))


def test_explicit_pass_writes_usage_log(tmp_path):
    m1 = random_walk_m1(start="2024-03-04", days=3)
    log = tmp_path / "h.log"
    res = run_backtest(m1, MACross(fast=3, slow=8), symbol="X", spec=SPEC, timeframe="M15",
                       segments=REAL, holdout=HoldoutPass("ma_cross", log_path=log))
    assert res.n_decisions > 0
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "\tma_cross\tX\tM15\t2024-03-04" in lines[0]


def test_pass_must_be_holdoutpass():
    m1 = random_walk_m1(start="2024-03-04", days=2)
    with pytest.raises(TypeError):
        run_backtest(m1, MACross(fast=3, slow=8), symbol="X", spec=SPEC, timeframe="M15",
                     segments=REAL, holdout=True)


def test_truncation_check_is_protected_too():
    m1 = random_walk_m1(start="2024-03-04", days=4)
    with pytest.raises(HoldoutError):
        check_truncation(lambda: MACross(fast=3, slow=8), m1, [U("2024-03-05 12:00")],
                         symbol="X", spec=SPEC, timeframe="M15")


def test_synthetic_segments_are_explicit_not_default():
    assert config.settings()["segments"]["holdout"][0] == "2024-01-01"
    assert SYNTH_SEGMENTS["holdout"][0] > "2099"


def test_env_cannot_redirect_holdout_log(monkeypatch, tmp_path):
    monkeypatch.undo()                                     # 撤掉 conftest 的改指，看 config.path 本身
    monkeypatch.setenv("FX_HOLDOUT_LOG", str(tmp_path / "elsewhere.log"))
    assert config.path("holdout_log") == config.ROOT / "holdout_usage.log"
    monkeypatch.setenv("FX_RUNS_DIR", str(tmp_path))       # 其他鍵仍可覆蓋
    assert config.path("runs_dir") == tmp_path


def test_cli_holdout_flag_goes_through_engine(monkeypatch, tmp_path):
    m1 = random_walk_m1(start="2024-03-04", days=6)
    monkeypatch.setattr("fx.data.store.read_m1", lambda *a, **k: m1)
    log = tmp_path / "h.log"
    real = config.path
    monkeypatch.setattr(config, "path", lambda k: log if k == "holdout_log"
                        else (tmp_path / "runs" if k == "runs_dir" else real(k)))
    cli.main(["backtest", "--start", "2024-03-05", "--end", "2024-03-09", "--holdout", "--tag", "t"])
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "\tma_cross\tEURUSD\tM15\t2024-03-05" in lines[0]
