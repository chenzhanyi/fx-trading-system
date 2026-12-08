from __future__ import annotations

import json

import pytest

from fx.screen import core, pregate, v2
from screen_util import CFG, SEGS, make_strategy
from test_screen_v2_core_cohort import _freeze_v2, _v2_snapshot


def test_projected_trades_uses_utc_half_open_calendar_days():
    record = {"n_trades": 15, "data_range": {"start": "2016-01-01", "end": "2019-01-01"}}
    # 2016–2019 is 1096 days (leap year); 2015–2021 is 2192 days.
    assert pregate.projected_tune_trades(
        record, "2015-01-01T00:00:00+00:00", "2021-01-01T00:00:00+00:00") == 30
    assert pregate.projected_tune_trades(
        record, "2019-01-01T00:00:00+00:00", "2015-01-01T00:00:00+00:00") is None
    offset_record = {"n_trades": 1, "data_range": {
        "start": "2020-01-01T00:00:00+14:00", "end": "2020-01-02T00:00:00+14:00"}}
    assert pregate.projected_tune_trades(offset_record,
        "2019-12-31T00:00:00Z", "2020-01-02T00:00:00Z") == 2


@pytest.mark.parametrize("mode", ["off", "report", "enforce"])
def test_config_modes_and_only_missing_policy_defaults_off(mode):
    assert pregate.config({"pregate": {"mode": mode, "min_projected_trades": 3}})["mode"] == mode
    if mode == "off":
        assert pregate.config({"pregate": {"mode": mode, "min_projected_trades": 3}})["min_projected_trades"] == 3
    assert pregate.config({}) == {"mode": "off"}


@pytest.mark.parametrize("bad", [None, {}, {"mode": "bad", "min_projected_trades": 1},
                                  {"mode": "off"}, {"mode": True, "min_projected_trades": 1},
                                  {"mode": "report", "min_projected_trades": True},
                                  {"mode": "report", "min_projected_trades": "2"},
                                  {"mode": "report", "min_projected_trades": -1},
                                  {"mode": "report", "min_projected_trades": float("nan")}])
def test_config_rejects_malformed_policy(bad):
    with pytest.raises(ValueError):
        pregate.config({"pregate": bad})


def _current():
    return {"version": 2, "code_sha256": "code", "sheet_sha256": "sheet"}


def _record(path):
    (path / "校驗記錄.json").write_text(json.dumps({"version": 2, "code_sha256": "code",
        "sheet_sha256": "sheet", "n_trades": 30,
        "data_range": {"start": "2016-01-01", "end": "2019-01-01"}}), encoding="utf-8")


def test_evaluate_equality_pass_and_identity_mismatches_are_unknown(tmp_path):
    _record(tmp_path)
    settings = {"screen": {"pregate": {"mode": "report", "min_projected_trades": 30}},
                "segments": {"tune": ["2016-01-01", "2019-01-01"]}}
    assert pregate.evaluate(tmp_path, frozen=_current(), settings=settings)["status"] == "pass"
    for key, value in (("version", 3), ("code_sha256", "other"), ("sheet_sha256", "other")):
        current = {**_current(), key: value}
        assert pregate.evaluate(tmp_path, frozen=current, settings=settings)["status"] == "unknown"


@pytest.mark.parametrize("record_text", [None, "{bad json}", "[]", "{}", "[" * 100000 + "]" * 100000,
                                         b"\xff\xfe".decode("latin-1")])
def test_missing_or_malformed_verification_is_unknown(tmp_path, record_text):
    if record_text is not None:
        (tmp_path / "校驗記錄.json").write_text(record_text, encoding="utf-8")
    result = pregate.evaluate(tmp_path, frozen=_current(), settings={"screen": {
        "pregate": {"mode": "report", "min_projected_trades": 1}}, "segments": {"tune": ["2016-01-01", "2019-01-01"]}})
    assert result["status"] == "unknown"


def test_legacy_enforce_low_skips_runner_and_formal_artifacts(tmp_path, monkeypatch):
    directory = make_strategy(tmp_path / "strategies", "legacy_low")
    (directory / "校驗記錄.json").write_text(json.dumps({"version": 1,
        "code_sha256": json.loads((directory / "凍結.json").read_text())["current"]["code_sha256"],
        "sheet_sha256": json.loads((directory / "凍結.json").read_text())["current"]["sheet_sha256"],
        "n_trades": 0, "data_range": {"start": "2016-01-01", "end": "2019-01-01"}}), encoding="utf-8")
    monkeypatch.setattr(core, "run_many", lambda *a, **k: pytest.fail("low pregate must not run backtests"), raising=False)
    cfg = {**CFG, "pregate": {"mode": "enforce", "min_projected_trades": 1}}
    ctx = core.make_ctx(cfg=cfg, segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "cache", workers=1,
                        progress=lambda *_: None)
    result = core.screen([directory], ctx=ctx)
    assert result["skipped"][directory.name]["status"] == "low"
    assert not (directory / "篩選記錄.json").exists()
    assert (tmp_path / "screen_pregate" / f"{directory.name}.json").exists()


def test_v2_low_pregate_skips_runner_and_does_not_create_family_ledger(tmp_path, monkeypatch):
    directory = make_strategy(tmp_path / "strategies", "v2_low")
    frozen = _freeze_v2(directory, "v2_low", "B")
    (directory / "校驗記錄.json").write_text(json.dumps({"version": frozen["version"],
        "code_sha256": frozen["code_sha256"], "sheet_sha256": frozen["sheet_sha256"], "n_trades": 0,
        "data_range": {"start": "2016-01-01", "end": "2019-01-01"}}), encoding="utf-8")
    ledger = tmp_path / "family.sqlite3"
    from fx.data import config as data_config
    monkeypatch.setattr(data_config, "settings", lambda: {"screen": CFG, "segments": SEGS,
        "backtest": {"warmup_days": 30, "initial_balance": 10000},
        "screen_v2": {"family_ledger": str(ledger)}})
    monkeypatch.setattr(v2, "screen_v2", lambda *_a, **_k: pytest.fail("low pregate must not invoke v2 scorer"))
    cfg = {**CFG, "pregate": {"mode": "enforce", "min_projected_trades": 1}}
    ctx = core.make_ctx(cfg=cfg, segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "cache", workers=1,
                        progress=lambda *_: None)
    result = core.screen([directory], ctx=ctx, rules_submission=_v2_snapshot())
    assert result["skipped"][directory.name]["status"] == "low"
    assert not ledger.exists()
    assert not (directory / "篩選記錄.json").exists()


@pytest.mark.usefixtures("historical_class_a_screening")
@pytest.mark.parametrize("route", ["legacy", "v2"])
@pytest.mark.parametrize("disabled", [False, True])
def test_cli_no_pregate_enforce_low_integration(tmp_path, monkeypatch, route, disabled, capsys):
    from types import SimpleNamespace
    from fx import cli
    from fx.data import config as data_config

    strategies = tmp_path / "strategies"
    directory = make_strategy(strategies, f"cli_{route}_{str(disabled).lower()}")
    freeze = json.loads((directory / "凍結.json").read_text(encoding="utf-8"))["current"]
    if route == "v2":
        freeze = _freeze_v2(directory, directory.name, "A")
        snapshot = _v2_snapshot()
    else:
        snapshot = core.submission_snapshot(cfg=CFG, segments=SEGS)
    (directory / "校驗記錄.json").write_text(json.dumps({"version": freeze["version"],
        "code_sha256": freeze["code_sha256"], "sheet_sha256": freeze["sheet_sha256"],
        "n_trades": 0, "data_range": {"start": "2016-01-01", "end": "2019-01-01"}}), encoding="utf-8")
    settings = {"screen": {**CFG, "pregate": {"mode": "enforce", "min_projected_trades": 1}},
                "segments": SEGS, "backtest": {"warmup_days": 30, "initial_balance": 10000},
                "screen_v2": {"family_ledger": str(tmp_path / "families.sqlite3"),
                              "cohort_dir": str(tmp_path / "cohorts")}}
    monkeypatch.setattr(data_config, "settings", lambda: settings)
    monkeypatch.setattr(core, "submission_snapshot", lambda: snapshot)
    if route == "v2" and not disabled:
        # A low enforce result must stop before the remote A9 dispatch guard.
        monkeypatch.setenv("FX_SCREEN_WORKER", "remote")
    monkeypatch.setattr(cli, "_strategy_dir", lambda _code: directory)
    real_make_ctx = core.make_ctx
    monkeypatch.setattr(core, "make_ctx", lambda **kw: real_make_ctx(
        **kw, symbols={"EURUSD": {"pip_size": 0.0001, "contract_size": 100000}},
        data_dir=tmp_path, cache_dir=tmp_path / "cache"))
    invoked = []

    def zero_runner(specs, **_kwargs):
        invoked.extend(specs)
        return [{"trades": [], "n_rejects": 0, "seconds": 0.0, "cached": False} for _ in specs]

    monkeypatch.setattr(core, "run_many", zero_runner)
    monkeypatch.setattr(v2, "run_many", zero_runner)
    args = SimpleNamespace(code=directory.name, all=False, workers=1, rerun=False, tune_only=False,
                           submission_snapshot_file=None, no_pregate=disabled)
    cli.cmd_screen(args)
    output = capsys.readouterr().out
    if disabled:
        assert invoked, "--no-pregate should let low/unknown targets reach the real scorer"
        assert "已寫 strategies/" in output
    else:
        assert invoked == []
        if route == "legacy":
            assert "已跳過" in output
        else:
            assert json.loads((tmp_path / "screen_pregate" / f"{directory.name}.json").read_text())["status"] == "low"


def test_unknown_verification_does_not_enforce_skip(tmp_path, monkeypatch):
    directory = make_strategy(tmp_path / "strategies", "unknown_run")
    ctx = core.make_ctx(cfg={**CFG, "pregate": {"mode": "enforce", "min_projected_trades": 1}},
                        segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "cache", workers=1,
                        progress=lambda *_: None)
    observed = {}

    def scorer(targets, _ctx, **_kwargs):
        observed["targets"] = [t.code for t in targets]
        return {}

    monkeypatch.setattr(core, "screen_targets", scorer)
    result = core.screen([directory], ctx=ctx)
    assert observed["targets"] == [directory.name]
    assert directory.name not in result.get("skipped", {})
    assert result["records"] == {}
    report = json.loads((tmp_path / "screen_pregate" / "unknown_run.json").read_text())
    assert report["status"] == "unknown"


def test_legacy_real_scoring_preserves_formal_artifact_and_runspec_identity(tmp_path, monkeypatch):
    from fx.data import config as data_config

    policy_results, records, specs, summaries = [], [], [], []
    settings = {"screen": CFG, "segments": SEGS,
                "backtest": {"warmup_days": 30, "initial_balance": 10000}}
    monkeypatch.setattr(data_config, "settings", lambda: settings)
    snapshot = core.submission_snapshot(cfg=CFG, segments=SEGS)
    for run_mode in ("missing", "off", "report"):
        root = tmp_path / run_mode
        directory = make_strategy(root / "strategies", "same_strategy")
        frozen = json.loads((directory / "凍結.json").read_text(encoding="utf-8"))["current"]
        (directory / "校驗記錄.json").write_text(json.dumps({"version": frozen["version"],
            "code_sha256": frozen["code_sha256"], "sheet_sha256": frozen["sheet_sha256"],
            "n_trades": 15, "data_range": {"start": "2016-01-01", "end": "2019-01-01"}}), encoding="utf-8")
        policy_cfg = CFG if run_mode == "missing" else {**CFG, "pregate": {
            "mode": run_mode, "min_projected_trades": 30}}
        ctx = core.make_ctx(cfg=policy_cfg,
                            segments=SEGS, data_dir=root, cache_dir=root / "cache", workers=1,
                            symbols={"EURUSD": {"pip_size": 0.0001, "contract_size": 100000}}, progress=lambda *_: None)

        def realish_run_many(run_specs, **_kwargs):
            specs.append(run_specs[0])
            return [{"trades": [], "n_rejects": 0, "seconds": 0.0, "cached": False}
                    for _ in run_specs]

        monkeypatch.setattr(core, "run_many", realish_run_many)
        summary_path = root / "summary.json"
        result = core.screen([directory], ctx=ctx, summary_path=summary_path,
                             rules_submission=snapshot)
        on_disk = json.loads((directory / "篩選記錄.json").read_text(encoding="utf-8"))
        records.append(on_disk)
        policy_results.append(result)
        summaries.append(json.loads(summary_path.read_text(encoding="utf-8")))
    for record in records:
        record.pop("screened_at", None)
        record.pop("elapsed_seconds", None)
    assert records[0] == records[1] == records[2]
    assert all(rec["submission_snapshot_sha256"] == snapshot["snapshot_sha256"] for rec in records)
    assert all(result["records"]["same_strategy"]["gates"]["1"]["status"] == "fail"
               for result in policy_results)
    for summary in summaries:
        summary.pop("generated_at", None)
    assert summaries[0] == summaries[1] == summaries[2]
    assert specs[0].key() == specs[1].key() == specs[2].key()
    assert not (tmp_path / "off" / "screen_pregate" / "same_strategy.json").exists()
    report = json.loads((tmp_path / "report" / "screen_pregate" / "same_strategy.json").read_text())
    assert report["status"] == "low" and report["mode"] == "report"
    assert not (tmp_path / "missing" / "screen_pregate" / "same_strategy.json").exists()


@pytest.mark.usefixtures("historical_class_a_screening")
def test_v2_real_scoring_preserves_formal_artifact_and_runspec_identity(tmp_path, monkeypatch):
    from fx.data import config as data_config
    from fx.screen.v2_lineage import LineageLedger

    snapshot = _v2_snapshot()
    formal, spec_keys, family_ns = [], [], []
    for mode in ("missing", "off", "report"):
        root = tmp_path / mode
        directory = make_strategy(root / "strategies", "v2_same")
        _freeze_v2(directory, "v2-same-family", "A")
        frozen = json.loads((directory / "凍結.json").read_text(encoding="utf-8"))["current"]
        (directory / "校驗記錄.json").write_text(json.dumps({"version": frozen["version"],
            "code_sha256": frozen["code_sha256"], "sheet_sha256": frozen["sheet_sha256"],
            "n_trades": 15, "data_range": {"start": "2016-01-01", "end": "2019-01-01"}}), encoding="utf-8")
        ledger_path = root / "families.sqlite3"
        settings = {"screen": CFG, "segments": SEGS,
                    "backtest": {"warmup_days": 30, "initial_balance": 10000},
                    "screen_v2": {"family_ledger": str(ledger_path), "cohort_dir": str(root / "cohorts")}}
        monkeypatch.setattr(data_config, "settings", lambda: settings)
        policy_cfg = CFG if mode == "missing" else {**CFG, "pregate": {"mode": mode, "min_projected_trades": 30}}
        ctx = core.make_ctx(cfg=policy_cfg, segments=SEGS, data_dir=root, cache_dir=root / "cache", workers=1,
                            symbols={"EURUSD": {"pip_size": 0.0001, "contract_size": 100000}},
                            progress=lambda *_: None)
        specs = []

        def zero_trade_runner(run_specs, **_kwargs):
            specs.extend(run_specs)
            return [{"trades": [], "n_rejects": 0, "seconds": 0.0, "cached": False} for _ in run_specs]

        monkeypatch.setattr(v2, "run_many", zero_trade_runner)
        result = core.screen([directory], ctx=ctx, rules_submission=snapshot,
                             validation_log=root / "validation.log", request_id="same")
        record = json.loads((directory / "篩選記錄.json").read_text(encoding="utf-8"))
        assert result["records"][directory.name]["submission_snapshot_sha256"] == snapshot["snapshot_sha256"]
        assert record["gates"]["A1"]["status"] == "fail"
        assert len(specs) == 1
        assert record["family_n"] == 1
        assert LineageLedger(ledger_path).family_n("EURUSD", "v2-same-family") == 1
        assert (root / "screen_pregate" / "v2_same.json").exists() is (mode == "report")
        record.pop("screened_at", None)
        record.pop("elapsed_seconds", None)
        formal.append(record)
        spec_keys.append(specs[0].key())
        family_ns.append(LineageLedger(ledger_path).family_n("EURUSD", "v2-same-family"))
    assert formal[0] == formal[1] == formal[2]
    assert spec_keys[0] == spec_keys[1] == spec_keys[2]
    assert family_ns == [1, 1, 1]


def test_web_queue_consumes_identity_bound_pregate_skip(tmp_path, monkeypatch):
    from fx.web import screen_jobs
    from fx.web.screen_jobs import ScreenJobManager

    fz = {"version": 1, "sheet_sha256": "a" * 64, "code_sha256": "b" * 64}
    monkeypatch.setattr(screen_jobs, "strategy_snapshot", lambda *args, **kwargs: ("sample", fz, None, []))
    monkeypatch.setattr(screen_jobs, "_record_state", lambda *args: "stale")
    jid = "c" * 12
    job = {"id": jid, "request_id": jid, "code": "sample", "version": 1,
           **fz, "worker": "local", "state": "running", "admission_requeues": 0,
           "rules_submission": core.submission_snapshot()}

    def runner(_argv, _env, _cwd, *, on_start, on_progress):
        on_progress("SCREEN_PREGATE_SKIPPED " + json.dumps({
            "request_id": jid, "code": "sample", "version": 1,
            "sheet_sha256": fz["sheet_sha256"], "code_sha256": fz["code_sha256"],
            "reason": "觸發頻率不足"}))
        return 0, None

    manager = ScreenJobManager(tmp_path / "strategies", tmp_path / "data", cwd=tmp_path, runner=runner)
    try:
        with manager._condition:
            manager._jobs[jid] = job
            manager._latest["sample"] = [jid]
            manager._runinfo[jid] = {"admission": None, "gate": None}
        manager._execute(job)
        assert manager.get("sample")["state"] == "skipped"
        assert "已跳過（觸發頻率不足）" in manager.get("sample")["message"]
        assert manager.listing()["summary"]["skipped"] == 1
    finally:
        manager.shutdown()


@pytest.mark.parametrize("mode", ["report", "enforce"])
def test_deeply_nested_verification_record_never_aborts_screening(tmp_path, monkeypatch, mode):
    directory = make_strategy(tmp_path / "strategies", "nested_run")
    (directory / "校驗記錄.json").write_text("[" * 100000 + "]" * 100000, encoding="utf-8")
    ctx = core.make_ctx(cfg={**CFG, "pregate": {"mode": mode, "min_projected_trades": 1}},
                        segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "cache", workers=1,
                        progress=lambda *_: None)
    observed = {}

    def scorer(targets, _ctx, **_kwargs):
        observed["targets"] = [t.code for t in targets]
        return {}

    monkeypatch.setattr(core, "screen_targets", scorer)
    result = core.screen([directory], ctx=ctx)
    assert observed["targets"] == [directory.name]
    assert directory.name not in result.get("skipped", {})
    report = json.loads((tmp_path / "screen_pregate" / "nested_run.json").read_text())
    assert report["status"] == "unknown"
