import hashlib
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from fx import cli
from fx.backtest import CostModel, Sizing
from fx.backtest.costs import FIELDS, cost_mismatch, validate_cost_settings
from fx.bridge.livestore import LiveStore
from fx.data import config, spread_report, store
from conftest import SYNTH_SEGMENTS, make_m1


FX_SESSION = {"week_open": "Sun 17:00", "week_close": "Fri 17:00", "daily_break": None}


def _spread_frame(times, spreads, *, source="archive"):
    frame = make_m1(times, mids=[1.1] * len(times), spread=0, source=source)
    frame["bid_close"] = 0.0
    frame["ask_close"] = list(spreads)
    return frame


def test_m1_spread_stats_groups_and_quantiles_in_utc():
    frame = _spread_frame(["2024-01-02T03:10Z", "2024-01-02T03:20Z", "2024-01-02T03:30Z"],
                          [.0001, .0002, .0003])
    got = spread_report.m1_spread_stats(frame, .0001, by=("source", "year", "hour"), session=FX_SESSION)
    assert got.loc[0, "hour"] == 3
    assert got.loc[0, "spread_n"] == 3
    assert got.loc[0, "spread_median"] == pytest.approx(2)
    assert got.loc[0, "spread_mean"] == pytest.approx(2)
    assert got.loc[0, "spread_p10"] == pytest.approx(1.2)
    assert got.loc[0, "spread_p90"] == pytest.approx(2.8)
    assert got.loc[0, "spread_p99"] == pytest.approx(2.98)
    assert "hour" not in spread_report.m1_spread_stats(frame, .0001, session=FX_SESSION).columns


def test_m1_stats_exclude_session_closure():
    frame = _spread_frame(["2024-07-05T20:59Z", "2024-07-06T12:00Z", "2024-07-07T21:00Z"],
                          [.0001, .01, .0003])
    got = spread_report.m1_spread_stats(frame, .0001, by=("source",), session=FX_SESSION)
    assert got.spread_n.item() == 2
    assert got.spread_median.item() == pytest.approx(2)


def test_live_stats_convert_spread_avg_points_and_keep_backfill_counts():
    frame = _spread_frame(["2024-01-02T03:10Z", "2024-01-02T03:11Z"], [.0002, .0003])
    frame["spread_avg"] = [20, 30]
    frame["point"] = [.00001, .00001]
    frame["backfill"] = [False, True]
    got = spread_report.live_spread_stats(frame, .0001, by=("source",), session=FX_SESSION)
    assert got.spread_avg_median.item() == pytest.approx(2.5)
    assert got.backfill_n.item() == 1 and got.live_n.item() == 1


@pytest.mark.parametrize("median,baseline,expected_ratio,expected_flag", [
    (2.1, 1.0, 2.1, True), (2.0, 1.0, 2.0, False),
    (.49, 1.0, .49, True), (.5, 1.0, .5, False), (2.0, None, None, None),
])
def test_compare_fold_boundaries(median, baseline, expected_ratio, expected_flag):
    observed = pd.DataFrame([{"source": "demo", "year": 2024, "hour": 3, "spread_median": median}])
    got = spread_report.compare(observed, baseline).iloc[0]
    assert got.ratio == expected_ratio
    assert got.different == expected_flag


def _live_rows(times, spreads, spread_avg, *, point=.00001, backfill=None):
    rows = _spread_frame(times, spreads).drop(columns=["volume", "source"])
    n = len(rows)
    rows["ticks"] = 60
    rows["spread_close"] = spread_avg
    rows["spread_max"] = spread_avg
    rows["spread_avg"] = spread_avg
    rows["spread_n"] = 60
    rows["backfill"] = backfill or [False] * n
    rows["ask_rule"] = "live_avg"
    rows["ask_spread_pts"] = spread_avg
    rows["ask_reference_n"] = 0
    rows["ask_reference_sessions"] = 0
    rows["point"] = point
    rows["digits"] = 5
    rows["recv_time"] = pd.to_datetime(times, utc=True) + pd.Timedelta(seconds=1)
    rows["offset_s"] = 0
    rows["offset_from"] = "test"
    rows["time_server"] = 0
    return rows


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_cli_builds_real_report_filters_years_and_leaves_inputs_unchanged(monkeypatch, tmp_path, capsys):
    data_dir = tmp_path / "data"
    live_dir = data_dir / "live"
    monkeypatch.setenv("FX_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FX_LIVE_DIR", str(live_dir))

    archive = _spread_frame(["2020-01-07T03:00Z", "2020-01-07T03:01Z"], [.0001, .0003], source="archive")
    oanda = _spread_frame(["2020-01-07T03:02Z", "2020-01-07T03:03Z"], [.00015, .00025], source="oanda")
    later = _spread_frame(["2021-01-07T03:00Z"], [.0006], source="archive")
    store.merge_write(data_dir, "EURUSD", pd.concat([archive, oanda, later], ignore_index=True))
    live_store = LiveStore(live_dir)
    live = _live_rows(["2020-01-07T03:00Z", "2020-01-07T03:01Z"], [.00041, .00043], [41, 43])
    live_store.write("demo", "EURUSD", live)

    source_files = [*data_dir.rglob("*.parquet")]
    before = {path: _sha(path) for path in source_files}
    out = tmp_path / "reports"
    cli.main(["data", "spread-report", "--symbol", "EURUSD", "--years", "2020",
              "--live-source", "demo", "--out", str(out)])
    stdout = capsys.readouterr().out

    json_path, md_path = out / "EURUSD-spread.json", out / "EURUSD-spread.md"
    report = json.loads(json_path.read_text(encoding="utf-8"))
    markdown = md_path.read_text(encoding="utf-8")
    assert {row["source"] for row in report["archive"]} == {"archive", "oanda"}
    archive_row = next(row for row in report["archive"] if row["source"] == "archive")
    oanda_row = next(row for row in report["archive"] if row["source"] == "oanda")
    assert archive_row["spread_median"] == pytest.approx(2)
    assert oanda_row["spread_median"] == pytest.approx(2)
    assert report["archive_pooled_median"] == pytest.approx(2)
    live_row = report["live"][0]
    assert live_row["source"] == "demo" and live_row["year"] == 2020
    assert live_row["spread_median"] == pytest.approx(4.2)
    comparison = next(row for row in report["comparison"] if row["source"] == "demo")
    assert comparison["ratio"] == pytest.approx(2.1)
    assert comparison["different"] is True
    assert "歷史原始數據" in markdown and "與歷史中位數比較" in markdown
    assert "摘要：" in stdout and "超過 2 倍差異 1 組" in stdout
    assert "demo 2020" in stdout
    assert all(_sha(path) == digest for path, digest in before.items())
    assert not any(row.get("year") == 2021 for row in report["archive"])


def test_cli_no_data_reports_actionable_chinese_hints(monkeypatch, tmp_path, capsys):
    data_dir = tmp_path / "empty-data"
    monkeypatch.setenv("FX_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FX_LIVE_DIR", str(data_dir / "live"))
    out = tmp_path / "empty-reports"
    cli.main(["data", "spread-report", "--symbol", "EURUSD", "--live-source", "demo", "--out", str(out)])
    stdout = capsys.readouterr().out
    report = json.loads((out / "EURUSD-spread.json").read_text(encoding="utf-8"))
    markdown = (out / "EURUSD-spread.md").read_text(encoding="utf-8")
    assert len(report["hints"]) == 2
    assert "歷史 M1 無可用資料" in stdout and "實時 M1 無可用資料" in stdout
    assert "歷史 M1 無可用資料" in markdown and "實時 M1 無可用資料" in markdown
    assert report["archive"] == [] and report["live"] == []


def test_spread_floor_validation():
    with pytest.raises(ValueError, match="fixed.*spread_floor_pips"):
        CostModel("fixed", spread_floor_pips=0.5)
    for bad in (True, float("nan"), float("inf"), -0.1, "0.5"):
        with pytest.raises(ValueError, match="spread_floor_pips"):
            CostModel(spread_floor_pips=bad)
    validate_cost_settings({"spread_floor_pips": {"EURUSD": 0.5}})
    with pytest.raises(ValueError, match="spread_floor_pips"):
        validate_cost_settings({"spread_floor_pips": {"EURUSD": float("nan")}})


def test_spread_floor_widens_only_narrow_pairs_without_mutation():
    m1 = make_m1(["2020-01-06T00:00Z", "2020-01-06T00:01Z", "2020-01-06T00:02Z"])
    pip_size = 0.125  # Binary-exact spreads for checking the equality boundary.
    for field in FIELDS:
        m1[f"ask_{field}"] = m1[f"bid_{field}"] + [0.125, 0.25, 0.375]
    before = m1.copy(deep=True)

    assert CostModel().apply(m1, pip_size) is m1
    assert CostModel(spread_floor_pips=None).apply(m1, pip_size) is m1
    out = CostModel(spread_floor_pips=2).apply(m1, pip_size)

    assert out is not m1
    pd.testing.assert_frame_equal(m1, before, check_exact=True)
    pd.testing.assert_frame_equal(out.iloc[1:], before.iloc[1:], check_exact=True)
    pd.testing.assert_frame_equal(out[["time", "volume", "source"]], before[["time", "volume", "source"]])
    for field in FIELDS:
        bid, ask = f"bid_{field}", f"ask_{field}"
        mid = (before.at[0, bid] + before.at[0, ask]) / 2
        assert out.at[0, bid] == pytest.approx(mid - 0.125)
        assert out.at[0, ask] == pytest.approx(mid + 0.125)


def test_spread_floor_acceptance_uses_none_as_disabled():
    recorded = {"cost_model": "data", "spread_pips": None, "slippage_pips": 0}
    request = {"cost": "data", "spread": None, "slippage": 0}
    assert cost_mismatch(recorded, request) is None
    assert cost_mismatch({**recorded, "spread_floor_pips": None}, request) is None
    assert cost_mismatch(recorded, {**request, "spread_floor_pips": None}) is None
    assert "spread_floor_pips" in cost_mismatch({**recorded, "spread_floor_pips": 0}, request)


def test_explicit_none_keeps_default_ledger_fingerprint():
    from data import gen_batch3_golden as cases
    from fx import backtest
    from fx.stratgen.verify import _jsonable_trades

    def run_with_none(m1, strategy, **options):
        return backtest.run_backtest(m1, strategy, **options, cost=CostModel(spread_floor_pips=None))

    explicit_api = SimpleNamespace(Open=backtest.Open, Close=backtest.Close, PlaceOrder=backtest.PlaceOrder,
                                   Sizing=backtest.Sizing, run_backtest=run_with_none)
    implicit = cases.scenarios(backtest)
    explicit = cases.scenarios(explicit_api)
    assert implicit["limit_intrabar"].trades and implicit["limit_intrabar"].orders
    assert implicit["rejected_order"].rejects
    for name, result in implicit.items():
        assert _jsonable_trades(explicit[name]) == _jsonable_trades(result), name


def test_backtest_cli_spread_floor_config_override_and_web_skip(monkeypatch, tmp_path):
    from fx import backtest
    from fx.backtest import ledger

    settings = config.settings()
    settings["backtest"]["spread_floor_pips"] = {"EURUSD": 0.4}
    settings["segments"] = SYNTH_SEGMENTS
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.setattr(config, "path", lambda _key: tmp_path / "runs")
    monkeypatch.setattr(store, "read_m1", lambda *_args, **_kwargs: make_m1(["2020-01-06T00:00Z"]))

    captured = {}

    def run_backtest(_m1, _strategy, *, cost, **_options):
        captured["cost"] = cost

    def write_run(_dest, _result, params):
        captured["params"] = params
        return {}

    monkeypatch.setattr(backtest, "run_backtest", run_backtest)
    monkeypatch.setattr(ledger, "write_run", write_run)
    monkeypatch.delenv("FX_WEB_BACKTEST", raising=False)
    args = ["backtest", "--start", "2020-01-06", "--end", "2020-01-07", "--symbol", "EURUSD"]
    cli.main(args)
    assert captured["cost"].spread_floor_pips == captured["params"]["spread_floor_pips"] == 0.4
    cli.main([*args, "--spread-floor", "0.8"])
    assert captured["cost"].spread_floor_pips == captured["params"]["spread_floor_pips"] == 0.8

    monkeypatch.setenv("FX_WEB_BACKTEST", "1")
    cli.main([*args, "--spread-floor", "0.8"])
    assert captured["cost"].spread_floor_pips is None
    assert "spread_floor_pips" not in captured["params"]

    monkeypatch.delenv("FX_WEB_BACKTEST")
    cmd_backtest = cli.cmd_backtest

    def optimize_backtest(args):
        args.use_spread_floor = False
        return cmd_backtest(args)

    monkeypatch.setattr(cli, "cmd_backtest", optimize_backtest)
    cli.main(args)
    assert captured["cost"].spread_floor_pips is None
    assert "spread_floor_pips" not in captured["params"]


def test_shadow_saves_opt_in_only_and_keeps_strict_engine_digest(tmp_path):
    from fx.shadow.runner import _new_execution, register
    from test_shadow import frozen_strategy

    strategy = frozen_strategy(tmp_path)
    common = dict(symbols={"EURUSD": config.symbol("EURUSD")}, sizing=Sizing("fixed", lots=0.1),
                  initial_balance=10000, warmup_days=0, simulated=True, now="2024-07-10T10:00:00Z")
    root = tmp_path / "shadow"
    default = register(root, "default", strategy, "sim", cost=CostModel(), **common)
    saved, _ = default.info()
    assert saved["cost"] == {"mode": "data", "spread_pips": None, "slippage_pips": 0.0}
    assert _new_execution(default, saved).cost.spread_floor_pips is None

    enabled = register(root, "enabled", strategy, "sim", cost=CostModel(spread_floor_pips=0.5), **common)
    enabled_settings, _ = enabled.info()
    assert enabled_settings["cost"]["spread_floor_pips"] == 0.5
    assert _new_execution(enabled, enabled_settings).cost.spread_floor_pips == 0.5
    # Engine integrity stays strict: any other dependency digest is refused.
    for settings in (saved, enabled_settings):
        with pytest.raises(ValueError, match="引擎版本與影子賬本不同"):
            _new_execution(default, {**settings, "deps_sha256": "0" * 64})


def test_remote_worker_handshake_refuses_any_other_engine_digest():
    from fx.shadow.remote import RemoteError, RemoteWorker
    from fx.stratgen.freeze import deps_sha256

    current = deps_sha256()["combined"]
    sent = []

    def fake_request(payload, timeout=None):
        sent.append(payload["op"])
        if payload["op"] == "ping":
            return {"ok": True, "protocol": 1, "deps_sha256": current}
        return {"ok": True}

    worker = RemoteWorker(host=None)
    worker._request = fake_request
    with pytest.raises(RemoteError, match="worker_incompatible"):
        worker.initialize({"id": "p", "deps_sha256": "0" * 64, "cost": {"mode": "data"}}, "", {})
    assert sent == ["ping"] and not worker.ready
    worker.initialize({"id": "p", "deps_sha256": current, "cost": {"mode": "data"}}, "", {})
    assert sent == ["ping", "ping", "init"] and worker.ready



@pytest.mark.parametrize("symbol, floors, expected", [
    ("EURUSD", {"EURUSD": 0.4}, 0.4), ("EURUSD", {"XAUUSD": 30.0}, None), ("EURUSD", {}, None)])
def test_verify_prepare_picks_spread_floor_by_sheet_symbol(monkeypatch, tmp_path, symbol, floors, expected):
    from fx.stratgen import verify
    from test_shadow import frozen_strategy

    settings = config.settings()
    settings["backtest"]["spread_floor_pips"] = floors
    monkeypatch.setattr(config, "settings", lambda: settings)
    strategy = frozen_strategy(tmp_path, symbol=symbol)
    m1 = make_m1(["2020-01-06T00:00Z", "2020-01-06T00:01Z"])
    setup = verify.prepare(strategy, "2020-01-06", "2020-01-07", m1=m1, segments=SYNTH_SEGMENTS,
                           spec=config.symbol(symbol))
    assert setup.kwargs["cost"].spread_floor_pips == expected


@pytest.mark.parametrize("floors, expected", [({"XAUUSD": 30.0}, 30.0), ({"EURUSD": 0.4}, None), ({}, None)])
def test_shadow_cli_add_picks_spread_floor_by_sheet_symbol(monkeypatch, tmp_path, capsys, floors, expected):
    from argparse import Namespace

    from fx.shadow import cli as shadow_cli
    from fx.shadow.runner import journal_for
    from fx.strategies import loader
    from test_shadow import frozen_strategy

    strategy = frozen_strategy(tmp_path, "XAUUSD")
    monkeypatch.setattr(loader, "STRATEGIES_DIR", tmp_path)
    settings = {"backtest": {"sizing": "fixed", "lots": 0.1, "risk_pct": 1.0,
                             "initial_balance": 10000, "warmup_days": 0, "cost_model": "data",
                             "spread_pips": None, "slippage_pips": 0.0, "spread_floor_pips": floors},
                "shadow": {"directory": str(tmp_path / "shadow"), "source_digits": {}}}
    settings["runs_dir"] = str(tmp_path / "runs")  # CLI manual and automatic registration share a work lease.
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.setattr(shadow_cli, "journal_root", lambda _settings: tmp_path / "shadow")
    args = Namespace(shadow_action="add", name="gold-floor", strategy=strategy.name, source="fxcm-usddemo02",
                     simulated=False, balance=None, slippage=None, warmup_days=None, lots=None, risk=None)
    shadow_cli.command(args)
    cost = journal_for(tmp_path / "shadow", "gold-floor").info()[0]["cost"]
    assert cost.get("spread_floor_pips") == expected
    assert ("spread_floor_pips" in cost) == (expected is not None)
