import json
import time

import numpy as np
import pandas as pd
import pytest

from fx.web.api import App
from fx.web.jobs import (JobManager, build_argv, build_rerun_preview,
                         rerun_audit_from_preview)
from fx.web.api import ApiError
from fx.strategies import REGISTRY
from fx.data import config

REAL_SETTINGS = config.settings



def _fixture(tmp_path, monkeypatch, *, legacy=False):
    runs = tmp_path / "runs"
    run = runs / "old-run"
    run.mkdir(parents=True)
    params = {
        "strategy_key": "ma_cross", "symbol": "EURUSD", "timeframe": "H1",
        "start": "2020-01-01T00:00:00+00:00", "end": "2020-02-01T00:00:00+00:00",
        "cost_model": "data", "spread_pips": None, "slippage_pips": 0.2,
        "sizing": "risk", "risk_pct": 1.0, "lots": None, "initial_balance": 10000,
        "strategy_params": dict(REGISTRY["ma_cross"]().params), "strategy_freeze": {"status": "builtin", "version": "old"},
    }
    if not legacy:
        params.update(warmup_from="2019-12-02T00:00:00+00:00", spread_floor_enabled=True,
                      spread_floor_pips=0.5, commission_usd_per_lot=7, trade_through_pips=0.1)
    (run / "params.json").write_text(json.dumps(params), encoding="utf-8")
    app = App(runs, tmp_path / "data", {"tune": ("2000-01-01", "2020-01-01"),
             "validate": ("2020-01-01", "2022-01-01"), "holdout": ("2022-01-01", "2030-01-01")},
             config.symbols(), REGISTRY, strategies_dir=tmp_path)
    monkeypatch.setattr("fx.data.config.settings", lambda: {"backtest": {"warmup_days": 30}})
    return app


def test_preview_pins_known_warmup_and_discloses_web_floor_policy(tmp_path, monkeypatch):
    app = _fixture(tmp_path, monkeypatch)
    preview = build_rerun_preview(app, "old-run", {})
    assert preview["request"]["warmup_days"] == 30
    floor = next(row for row in preview["rows"] if row["field"] == "spread_floor_enabled")
    assert floor["original"] is True and floor["proposed"] is False and floor["status"] == "changed"
    assert floor["policy"]
    assert len(preview["fingerprint"]) == 64


def test_legacy_preview_marks_missing_history_unknown_and_is_stable(tmp_path, monkeypatch):
    app = _fixture(tmp_path, monkeypatch, legacy=True)
    first = build_rerun_preview(app, "old-run", {})
    again = build_rerun_preview(app, "old-run", {})
    assert first["fingerprint"] == again["fingerprint"]
    assert first["request"]["warmup_days"] == 30
    floor = next(row for row in first["rows"] if row["field"] == "spread_floor_enabled")
    assert floor["status"] == "unknown" and floor["original"] is None
    assert "固定目前 CLI 預設" in first["summary"]


def test_preview_compares_recorded_strategy_identity_not_registry_resolution(tmp_path, monkeypatch):
    app = _fixture(tmp_path, monkeypatch)
    source_path = app.run_dir("old-run") / "params.json"
    source = json.loads(source_path.read_text(encoding="utf-8"))
    source["strategy_key"] = "old_key"
    source["strategy"] = REGISTRY["ma_cross"].__name__
    source_path.write_text(json.dumps(source), encoding="utf-8")
    app._json_cache.clear()

    assert app.strategy_key(source, "old-run") == "ma_cross"
    preview = build_rerun_preview(app, "old-run", {})
    row = next(row for row in preview["rows"] if row["field"] == "strategy")
    assert preview["request"]["strategy"] == "ma_cross"
    assert row["original"] == "old_key" and row["new"] == "ma_cross"
    assert row["status"] == "changed"


def test_preview_uses_recorded_class_name_fallback_and_keeps_freeze_hash(tmp_path, monkeypatch):
    app = _fixture(tmp_path, monkeypatch)
    source_path = app.run_dir("old-run") / "params.json"
    source = json.loads(source_path.read_text(encoding="utf-8"))
    source.pop("strategy_key")
    source["strategy"] = REGISTRY["ma_cross"].__name__
    source["strategy_freeze"] = {"code_sha256": "historical-code-hash"}
    source_path.write_text(json.dumps(source), encoding="utf-8")
    app._json_cache.clear()

    preview = build_rerun_preview(app, "old-run", {})
    strategy = next(row for row in preview["rows"] if row["field"] == "strategy")
    freeze = next(row for row in preview["rows"] if row["field"] == "strategy_freeze")
    assert preview["request"]["strategy"] == "ma_cross"
    assert strategy["original"] == REGISTRY["ma_cross"].__name__
    assert strategy["status"] == "changed"
    assert freeze["original"] == {"code_sha256": "historical-code-hash"}
    assert freeze["known"] is True


def test_preview_keeps_data_mode_spread_cli_value_and_marks_absent_identity_unknown(tmp_path, monkeypatch):
    app = _fixture(tmp_path, monkeypatch)
    source_path = app.run_dir("old-run") / "params.json"
    source = json.loads(source_path.read_text(encoding="utf-8"))
    source.pop("strategy_key")
    source.pop("strategy", None)
    source_path.write_text(json.dumps(source), encoding="utf-8")
    resolved_run_id = "old_ma_cross_run"
    app.run_dir("old-run").rename(app.runs_dir / resolved_run_id)
    app._json_cache.clear()

    preview = build_rerun_preview(app, resolved_run_id, {"spread": 1.5})
    strategy = next(row for row in preview["rows"] if row["field"] == "strategy")
    spread = next(row for row in preview["rows"] if row["field"] == "spread_pips")
    assert strategy["status"] == "unknown" and strategy["original"] is None
    assert spread["new"] == 1.5 and preview["request"]["spread"] == 1.5
    assert "數據自帶點差" in spread["policy"]
    assert "--spread" in build_argv(preview["request"], "preview-test")


@pytest.mark.parametrize("spread", [None, 1.5])
def test_confirmed_rerun_reaches_cli_and_records_legacy_conditions(tmp_path, monkeypatch, spread):
    import fx.cli as cli
    from fx.data import store

    app = _fixture(tmp_path, monkeypatch)
    form = {"base_run": "old-run", "strategy": "ma_cross", "symbol": "EURUSD", "tf": "H1",
            "start": "2020-01-01", "end": "2020-01-03", "cost": "data", "spread": spread,
            "slippage": 0.2, "sizing": "risk", "risk": 1.0, "lots": None,
            "balance": 10000, "commission_usd_per_lot": 7, "trade_through_pips": 0.1,
            "params": dict(REGISTRY["ma_cross"]().params)}
    source_path = app.run_dir("old-run") / "params.json"
    source = json.loads(source_path.read_text())
    source.update(warmup_from="2019-12-25T00:00:00+00:00", strategy_freeze={"status": "builtin", "code_sha256": "legacy"})
    source_path.write_text(json.dumps(source), encoding="utf-8")
    app._json_cache.clear()
    preview = build_rerun_preview(app, "old-run", form)
    cli_argv = build_argv(preview["request"], "preview-test")
    if spread is None:
        assert "--spread" not in cli_argv
    else:
        spread_arg = cli_argv.index("--spread")
        assert cli_argv[spread_arg + 1] == "1.5"
        spread_row = next(row for row in preview["rows"] if row["field"] == "spread_pips")
        assert spread_row["new"] == 1.5 and spread_row["policy"]
    assert preview["request"]["warmup_days"] == 7
    warm = next(row for row in preview["rows"] if row["field"] == "warmup")
    assert warm["original"] == 7 and warm["new"] == 7 and warm["inherited"] is True
    assert preview["request"]["params"] == form["params"]  # CLI only receives validated overrides.
    assert preview["request"]["_effective_strategy_params"] == REGISTRY["ma_cross"]().params

    manager = JobManager(app, workers=0, queue_capacity=1)
    try:
        with pytest.raises(ApiError) as missing:
            manager.submit(form, require_preview=True)
        assert missing.value.status == 409
        with pytest.raises(ApiError) as stale:
            manager.submit({**form, "preview_fingerprint": "stale"}, require_preview=True)
        assert stale.value.status == 409
    finally:
        manager.shutdown()

    # The CLI checks a changed implementation before attempting to load the market.
    bad_audit = rerun_audit_from_preview("old-run", preview)
    bad_audit["strategy_freeze"] = {"status": "builtin", "code_sha256": "different"}
    monkeypatch.setenv("FX_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("FX_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FX_WEB_BACKTEST", "1")
    monkeypatch.setenv("FX_RERUN_AUDIT", json.dumps(bad_audit))
    monkeypatch.setattr(cli.config, "settings", REAL_SETTINGS)
    monkeypatch.setattr(store, "read_m1", lambda *_args, **_kwargs: pytest.fail("must reject before data read"))
    argv = build_argv(preview["request"], "guard-test")[3:]
    with pytest.raises(SystemExit, match="策略 registry 實作已在確認後變更"):
        cli.main(argv)

    # Deterministic synthetic market used by the real CLI execution path.
    times = pd.date_range("2019-12-25", "2020-01-04", freq="min", inclusive="left", tz="UTC")
    wave = 1.1 + 0.003 * np.sin(np.arange(len(times)) / 47) + 0.0003 * np.sin(np.arange(len(times)) / 7)
    frame = pd.DataFrame({"time": times, "bid_open": wave, "bid_high": wave + 0.00008,
                          "bid_low": wave - 0.00008, "bid_close": wave + 0.00001,
                          "ask_open": wave + 0.0001, "ask_high": wave + 0.00018,
                          "ask_low": wave + 0.00002, "ask_close": wave + 0.00011,
                          "volume": 1.0, "source": "fixture"})
    store.merge_write(app.data_dir, "EURUSD", frame)

    manager = JobManager(app, workers=1, queue_capacity=1)
    try:
        submitted = manager.submit({**form, "preview_fingerprint": preview["fingerprint"]}, require_preview=True)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            current = manager.get(submitted["id"])
            if current["status"] in ("done", "failed"):
                break
            time.sleep(0.02)
        assert current["status"] == "done", current["message"]
        assert current["run_id"]
    finally:
        manager.shutdown()
    result_dir = app.run_dir(current["run_id"])
    recorded = json.loads((result_dir / "params.json").read_text(encoding="utf-8"))
    assert recorded["warmup_from"] == "2019-12-25T00:00:00+00:00"
    assert recorded["spread_pips"] == spread
    assert recorded["spread_floor_enabled"] is False
    assert recorded["rerun_audit"]["fingerprint"] == preview["fingerprint"]
    assert recorded["rerun_audit"]["effective_strategy_params"] == preview["request"]["_effective_strategy_params"]
    audit_spread = next(row for row in recorded["rerun_audit"]["rows"] if row["field"] == "spread_pips")
    assert audit_spread["new"] == spread
    assert bool(audit_spread["policy"]) is (spread is not None)
