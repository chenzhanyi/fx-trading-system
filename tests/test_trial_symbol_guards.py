"""換品種試跑的把關（2026-12-08 裁定）與控制台回測入口的驗證段守衛。全部在 tmp，不碰真 strategies/。

- 點值有正規取得途徑（fx.backtest.symbol_info），寫死點值靜態檢查報 C10 警告；
- 寫死點值或依賴 COT 的已有策略，換品種試跑在後端直接拒絕；
- 需 COT 的收件想法不生成別的品種版本；
- 驗證段只給篩選流程，控制台各回測入口在後端拒跑驗證段與保留段。
"""
from __future__ import annotations

import pytest

from fx.backtest.symbol_info import point_size, tick_size
from fx.data import config
from fx.strategies import BUILTIN
from fx.strategies.loader import discover
from fx.stratgen import codecheck, pointsize, trial_symbol
from fx.web import jobs
from fx.web.api import ApiError, App

from screen_util import CODE as EDGE_CODE, freeze_now, make_strategy

SEGMENTS = config.settings()["segments"]
VALUES = pointsize.spec_values()


def test_symbol_info_reads_spec_per_symbol():
    assert point_size("EURUSD") == 0.0001 and point_size("XAUUSD") == 0.01
    assert tick_size("EURUSD") == pytest.approx(1e-5) and tick_size("XAUUSD") == pytest.approx(1e-3)
    with pytest.raises(ValueError):
        point_size("BTCUSD")


@pytest.mark.parametrize(("src", "hit"), [
    ('EURUSD_POINT = float("0.0001")\n', True),
    ("POINT_VALUE = 0.01  # XAUUSD\n", True),
    ("class S:\n    PIP_SIZE: float = 0.0001\n", True),
    ('DEFAULTS = {"point_size": 0.0001}\n', True),
    ("x = 1.1 - 20 * 0.0001\n", True),
    ('DEFAULTS = {"min_lot": 0.01, "lot_step": 0.01}\n', False),
    ("risk = equity * 0.01\n", False),
    ("from fx.backtest.symbol_info import point_size\nstop = 20 * point_size('EURUSD')\n", False),
])
def test_point_size_detector(src, hit):
    assert bool(pointsize.find(src, VALUES)) is hit


def _check(src):
    return codecheck.check_code(src, sheet_ids=set(), deleted_ids=set(), params=None)


def test_codecheck_warns_on_hardcoded_point_and_allows_symbol_info_import():
    hard = [f for f in _check(EDGE_CODE) if f.check == "C10"]
    assert hard and hard[0].level == "warning" and "point_size(ctx.symbol)" in hard[0].msg
    portable = EDGE_CODE.replace('* 0.0001', '* point_size(ctx.symbol)').replace(
        "import Close, Open", "import Close, Open\nfrom fx.backtest.symbol_info import point_size")
    found = _check(portable)
    assert not [f for f in found if f.check == "C10"]
    assert not [f for f in found if f.level == "error" and "import" in f.msg]


COT_CLASS = '''
    COT_REQUIREMENTS = [{"id": "eur", "contract_code": "099741", "report_type": "legacy",
                         "category": "noncommercial", "series": "futures_only", "fields": ["net"]}]
'''


@pytest.fixture()
def lib(tmp_path):
    sdir = tmp_path / "strategies"
    sdir.mkdir()
    make_strategy(sdir, "hard_pts")                                  # 寫死 EURUSD 點值
    d = make_strategy(sdir, "portable")
    src = (d / "strategy.py").read_text(encoding="utf-8")
    (d / "strategy.py").write_text(src.replace("from fx.backtest.strategy import Close, Open",
                                               "from fx.backtest.strategy import Close, Open\n"
                                               "from fx.backtest.symbol_info import point_size")
                                   .replace("* 0.0001", "* point_size(ctx.symbol)"), encoding="utf-8")
    freeze_now(d)
    d = make_strategy(sdir, "cot_user")
    src = (d / "strategy.py").read_text(encoding="utf-8").replace("* 0.0001", "* point_size(ctx.symbol)")
    src = src.replace("from fx.backtest.strategy import Close, Open",
                      "from fx.backtest.strategy import Close, Open\nfrom fx.backtest.symbol_info import point_size")
    (d / "strategy.py").write_text(src.replace('    title = "測試優勢策略"\n',
                                               '    title = "測試優勢策略"\n' + COT_CLASS), encoding="utf-8")
    freeze_now(d)
    return sdir


def test_cross_symbol_block_reasons(lib):
    assert trial_symbol.declared_symbol(lib / "hard_pts") == "EURUSD"
    assert trial_symbol.cross_symbol_block(lib / "hard_pts", "EURUSD") is None          # 同品種照跑
    why = trial_symbol.cross_symbol_block(lib / "hard_pts", "XAUUSD")
    assert why and "寫死" in why and "XAUUSD" in why
    assert trial_symbol.cross_symbol_block(lib / "portable", "XAUUSD") is None
    why = trial_symbol.cross_symbol_block(lib / "cot_user", "XAUUSD")
    assert why and "COT" in why and "EURUSD" in why


def _app(sdir, tmp_path):
    registry, errors = discover(sdir, reserved=set(BUILTIN))
    # 臨時庫沒有已核准 COT 契約 ⟹ cot_user 載不起來；把關只讀目錄裡的檔案，借 portable 的工廠登記即可
    registry.setdefault("cot_user", registry["portable"])
    runs = tmp_path / "runs"
    runs.mkdir(exist_ok=True)
    return App(runs_dir=runs, data_dir=tmp_path / "data", segments=SEGMENTS, symbols=config.symbols(),
               registry={**BUILTIN, **registry}, strategies_dir=sdir)


def _form(**kw):
    f = {"strategy": "portable", "symbol": "XAUUSD", "tf": "H1", "start": "2016-01-11", "end": "2016-02-13",
         "cost": "data", "slippage": 0, "sizing": "risk", "risk": 1, "balance": 10000, "params": {}}
    f.update(kw)
    return f


def test_console_backend_refuses_untrustworthy_cross_symbol_runs(lib, tmp_path):
    app = _app(lib, tmp_path)
    assert jobs.validate(app, _form())["symbol"] == "XAUUSD"
    assert jobs.validate(app, _form(strategy="hard_pts", symbol="EURUSD"))["symbol"] == "EURUSD"
    for code, word in (("hard_pts", "寫死"), ("cot_user", "COT")):
        with pytest.raises(ApiError) as e:
            jobs.validate(app, _form(strategy=code))
        assert e.value.status == 400 and word in e.value.message


@pytest.mark.parametrize("kw", [{"start": "2021-01-01", "end": "2021-06-01"},
                                {"start": "2020-06-01", "end": "2021-01-02"},
                                {"start": "2023-06-01", "end": "2024-01-01"}])
def test_console_backend_refuses_validation_segment(lib, tmp_path, kw):
    app = _app(lib, tmp_path)
    calls = []
    mgr = jobs.JobManager(app, runner=lambda *a, **k: calls.append(a) or (1, "", ""))
    try:
        with pytest.raises(ApiError) as e:
            mgr.submit(_form(symbol="EURUSD", **kw))
        assert e.value.status == 400 and "驗證段" in e.value.message and "篩選" in e.value.message
    finally:
        mgr.shutdown()
    assert calls == []
    # 調參段之內照常
    assert jobs.validate(app, _form(symbol="EURUSD", start="2020-06-01", end="2021-01-01"))


def test_cli_refuses_hardcoded_cross_symbol_before_loading_data(lib, monkeypatch):
    from fx import cli
    from fx.strategies import loader
    monkeypatch.setattr(loader, "STRATEGIES_DIR", lib)
    registry, _ = discover(lib, reserved=set(BUILTIN))
    import fx.strategies as fs
    monkeypatch.setitem(fs.REGISTRY, "hard_pts", registry["hard_pts"])
    with pytest.raises(SystemExit) as e:
        cli.main(["backtest", "--strategy", "hard_pts", "--symbol", "XAUUSD", "--tf", "H1",
                  "--start", "2016-01-11", "--end", "2016-02-13"])
    assert "寫死" in str(e.value)


def test_cot_idea_never_gets_other_symbol_version(tmp_path, monkeypatch):
    from fx.inbox import dependencies
    from test_inbox_trial_symbol import _inbox

    flow, inbox, row = _inbox(tmp_path)
    try:
        real = inbox.plan.source

        def cot_source(key):
            src = dict(real(key))
            src["dependency"] = {"blocked": False, "label": dependencies.COT_LABEL, "cot_binding": {"x": 1}}
            return src

        monkeypatch.setattr(inbox.plan, "source", cot_source)
        plan = inbox.create([row["key"]], {"symbol_mode": "all", "parallel": 1})["plan"]
        by_sym = {it["symbol"]: it for it in plan["items"]}
        assert by_sym["XAUUSD"]["status"] == "skipped" and "COT" in by_sym["XAUUSD"]["note"]
        assert by_sym["EURUSD"]["status"] in ("pending", "running")
    finally:
        inbox.shutdown()
        flow.shutdown()
