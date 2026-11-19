from __future__ import annotations

import json
import hashlib
from dataclasses import replace
from contextlib import nullcontext
import threading
from pathlib import Path

import pandas as pd
import pytest

from fx.data import config
from fx.screen import core, remote
from fx.screen.remote_worker import frozen_identity, validate_spec
from fx.screen.audit import make_trade_audit
from fx.screen.runs import RunSpec
from test_screen_v2_core_cohort import _freeze_v2, _v2_snapshot
from screen_util import freeze_now, make_strategy
import yaml


def _a9_spec(tmp_path):
    code_dir = make_strategy(tmp_path / "strategies", "a9_probe")
    sheet = (code_dir / "規則單.md").read_text(encoding="utf-8")
    sheet = sheet.replace("1–22", "固定").replace("5.0–50.0", "固定")
    (code_dir / "規則單.md").write_text(sheet, encoding="utf-8")
    freeze_now(code_dir)
    frozen = _freeze_v2(code_dir, "a9-probe-family", "A")
    system = core.system_sha256()
    snapshot = _v2_snapshot()
    intervals = snapshot["rules"]["config"]["intervals"]
    start = pd.Timestamp(intervals["development"]["start"]).tz_convert("UTC")
    end = pd.Timestamp(intervals["development"]["end_exclusive"]).tz_convert("UTC")
    segments = {"tune": [start.isoformat(), end.isoformat()],
                "validate": [start.isoformat(), end.isoformat()],
                "holdout": [intervals["holdout"]["start"], intervals["holdout"]["end_exclusive"]]}
    return RunSpec(
        code=code_dir.name, code_dir=str(code_dir), sheet_sha256=frozen["sheet_sha256"],
        code_sha256=frozen["code_sha256"], deps_combined=system["deps_combined"], symbol="EURUSD",
        spec=config.symbol("EURUSD"), timeframe="H1", start=start.isoformat(), end=end.isoformat(),
        params={"entry_hour": 8, "stop_pips": 20.0, "hold": 1},
        cost_mode="data", spread_pips=None, slippage_pips=0.0, lots=0.1,
        warmup_days=30, data_dir=str(tmp_path / "data"), segments=segments,
        initial_balance=10000.0, system_combined=system["combined"],
        screen_authorization={"protocol": "fx-screen-a9-v1", "stage": "first_round",
                              "classification": "A", "warmup_days": 30,
                              "rules_submission": snapshot})


def test_a9_contract_accepts_only_exact_official_a_interval(tmp_path):
    spec = _a9_spec(tmp_path)
    warm, end = validate_spec(spec, config.settings()["segments"], config.symbols(), a9_enabled=True)
    assert warm == pd.Timestamp("2014-12-02T00:00:00Z")
    assert end == pd.Timestamp("2024-01-01T00:00:00Z")
    validate_spec(spec, spec.segments, config.symbols(), a9_enabled=True)
    with pytest.raises(ValueError, match="尚未啟用"):
        validate_spec(spec, config.settings()["segments"], config.symbols(), a9_enabled=False)
    with pytest.raises(ValueError, match="官方九年"):
        validate_spec(replace(spec, end="2023-12-31T23:59:00Z"), config.settings()["segments"],
                      config.symbols(), a9_enabled=True)
    with pytest.raises(ValueError, match="官方九年"):
        validate_spec(replace(spec, cacheable=False), config.settings()["segments"],
                      config.symbols(), a9_enabled=True)
    with pytest.raises(ValueError, match="規則快照核驗失敗"):
        validate_spec(replace(spec, screen_authorization={**spec.screen_authorization,
                      "rules_submission": {**spec.screen_authorization["rules_submission"],
                                           "snapshot_sha256": "0" * 64}}),
                      config.settings()["segments"], config.symbols(), a9_enabled=True)


def test_a9_requires_controlled_frozen_a_identity(tmp_path):
    spec = _a9_spec(tmp_path)
    identity = frozen_identity(spec)
    assert identity["code_sha256"] == spec.code_sha256
    with pytest.raises(ValueError, match="RunSpec 與凍結策略"):
        frozen_identity(replace(spec, timeframe="M15"))
    with pytest.raises(ValueError, match="RunSpec 與凍結策略"):
        frozen_identity(replace(spec, params={**spec.params, "stop_pips": 19.0}))
    freeze_path = tmp_path / "strategies" / spec.code / "凍結.json"
    payload = json.loads(freeze_path.read_text(encoding="utf-8"))
    payload["current"]["screen_v2"]["classification"] = "B"
    freeze_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="受控 A 類"):
        frozen_identity(spec)


def test_a9_bundle_contains_code_contract_but_no_market_payload(tmp_path):
    spec = _a9_spec(tmp_path)
    archive = tmp_path / "bundle.zip"
    remote._make_bundle(archive, spec)
    import zipfile
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        assert "config/settings.yaml" in names
        assert "config/screen_v2.yaml" in names
        assert not any(name.startswith("data/m1/") for name in names)
        setting = yaml.safe_load(bundle.read("config/settings.yaml"))
        assert setting["screen_v2"]["remote_a9_enabled"] is True


def test_v2_entry_emits_a9_contract_only_when_explicitly_enabled(tmp_path, monkeypatch):
    from fx.screen import v2

    code_dir = make_strategy(tmp_path / "strategies", "a9_entry_probe")
    _freeze_v2(code_dir, "a9-entry-probe-family", "A")
    snapshot = _v2_snapshot()
    settings = {**config.settings(), "screen_v2": {
        "family_ledger": str(tmp_path / "families.sqlite3"), "remote_a9_enabled": True}}
    monkeypatch.setattr(config, "settings", lambda: settings)
    ctx = core.make_ctx(cfg=settings["screen"], segments=settings["segments"],
                        symbols=config.symbols(), data_dir=tmp_path,
                        cache_dir=tmp_path / "cache", workers=1, progress=lambda *_: None)
    seen = []

    def capture(targets, _ctx, *, ctx_by_class, **_kwargs):
        target = targets[0]
        spec = core._spec(ctx_by_class["A"], target, "development", target.defaults, "data", None,
                          0.0, "synthetic A9")
        seen.append(spec)
        raise RuntimeError("capture-only")

    monkeypatch.setattr(v2, "screen_v2", capture)
    with pytest.raises(RuntimeError, match="capture-only"):
        core.screen([code_dir], ctx=ctx, rules_submission=snapshot,
                    validation_log=tmp_path / "validation.log", request_id="synthetic-a9")
    assert seen[0].screen_authorization == {
        "protocol": "fx-screen-a9-v1", "stage": "first_round", "classification": "A",
        "warmup_days": 30,
        "rules_submission": snapshot}


def test_unsupported_a9_worker_is_refused_before_family_reservation(tmp_path, monkeypatch):
    from fx.screen import v2
    from fx.screen.v2_lineage import LineageLedger
    from fx.shadow.hosts import Host

    code_dir = make_strategy(tmp_path / "strategies", "a9_unsupported_probe")
    _freeze_v2(code_dir, "a9-unsupported-probe-family", "A")
    snapshot = _v2_snapshot()
    settings = {**config.settings(), "screen_v2": {
        "family_ledger": str(tmp_path / "families.sqlite3"), "remote_a9_enabled": True}}
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.setenv("FX_SCREEN_WORKER", "unsupported-office")
    host = Host("unsupported-office", "example.invalid", "worker", tmp_path / "identity",
                tmp_path / "known_hosts", market_cache_only=False)
    monkeypatch.setattr(remote, "assigned_host", lambda _worker: host)
    monkeypatch.setattr(v2, "screen_v2", lambda *_args, **_kwargs: pytest.fail("must refuse before scoring"))
    ctx = core.make_ctx(cfg=settings["screen"], segments=settings["segments"],
                        symbols=config.symbols(), data_dir=tmp_path, cache_dir=tmp_path / "cache",
                        workers=1, progress=lambda *_: None)
    outcome = core.screen([code_dir], ctx=ctx, rules_submission=snapshot,
                          validation_log=tmp_path / "validation.log", request_id="unsupported-a9")
    assert "市場快取唯讀" in outcome["refused"][code_dir.name]
    assert LineageLedger(settings["screen_v2"]["family_ledger"]).family_n(
        "EURUSD", "a9-unsupported-probe-family") is None


def test_a9_m1_strategy_requires_sender_to_select_local_before_reservation(tmp_path, monkeypatch):
    from fx.screen import v2
    from fx.screen.v2_lineage import LineageLedger

    code_dir = make_strategy(tmp_path / "strategies", "a9_m1_local_probe")
    sheet_path = code_dir / "規則單.md"
    sheet_path.write_text(sheet_path.read_text(encoding="utf-8").replace("判定週期 | H1", "判定週期 | M1"),
                          encoding="utf-8")
    freeze_now(code_dir)
    _freeze_v2(code_dir, "a9-m1-local-family", "A")
    snapshot = _v2_snapshot()
    settings = {**config.settings(), "screen_v2": {
        "family_ledger": str(tmp_path / "families.sqlite3"), "remote_a9_enabled": True}}
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.setenv("FX_SCREEN_WORKER", "windows-mt4")
    monkeypatch.setattr(remote, "assigned_host", lambda *_args: pytest.fail("M1 must be gated before host selection"))
    monkeypatch.setattr(v2, "screen_v2", lambda *_args, **_kwargs: pytest.fail("M1 must not be dispatched"))
    ctx = core.make_ctx(cfg=settings["screen"], segments=settings["segments"],
                        symbols=config.symbols(), data_dir=tmp_path, cache_dir=tmp_path / "cache",
                        workers=1, progress=lambda *_: None)
    outcome = core.screen([code_dir], ctx=ctx, rules_submission=snapshot,
                          validation_log=tmp_path / "validation.log", request_id="a9-m1-local")
    assert "本機派工" in outcome["refused"][code_dir.name]
    assert LineageLedger(settings["screen_v2"]["family_ledger"]).family_n(
        "EURUSD", "a9-m1-local-family") is None


def test_a9_refuses_workers_that_could_upload_market_data(tmp_path, monkeypatch):
    from fx.shadow.hosts import Host
    from fx.screen import remote as remote_module
    import threading

    spec = _a9_spec(tmp_path)
    host = Host("home", "example.invalid", "worker", tmp_path / "identity", tmp_path / "known_hosts",
                market_cache_only=False)
    monkeypatch.setattr(remote_module, "assigned_host", lambda _host_id: host)
    configured_segments = config.settings()["segments"]
    monkeypatch.setattr(remote_module.config, "settings", lambda: {
        "segments": configured_segments, "screen_v2": {"remote_a9_enabled": True}})
    with pytest.raises(ValueError, match="禁止上傳 M1"):
        remote_module.run_remote(host, spec, cancel_event=threading.Event())


def test_a9_sender_refuses_missing_full_year_before_staging(tmp_path, monkeypatch):
    from fx.screen import remote as remote_module
    from fx.shadow.hosts import Host
    from fx.web import market_cache

    spec = _a9_spec(tmp_path)
    host = Host("home", "example.invalid", "worker", tmp_path / "identity", tmp_path / "known_hosts",
                market_cache_only=True)
    configured_segments = config.settings()["segments"]
    monkeypatch.setattr(remote_module, "assigned_host", lambda _host_id: host)
    monkeypatch.setattr(remote_module.config, "settings", lambda: {
        "segments": configured_segments, "screen_v2": {"remote_a9_enabled": True},
        "backtest": {"warmup_days": 30}})
    objects = [market_cache.MarketObject("EURUSD", year, tmp_path / f"{year}.parquet", 1,
                                         f"{year:064x}", f"{year:064x}")
               for year in range(2015, 2024) if year != 2018]
    monkeypatch.setattr(market_cache, "market_objects", lambda *_args, **_kwargs: objects)
    monkeypatch.setattr(market_cache, "stage_objects",
                        lambda *_args, **_kwargs: pytest.fail("missing year must fail before staging"))
    with pytest.raises(ValueError, match="缺少正式九年行情年度"):
        remote_module.run_remote(host, spec, cancel_event=threading.Event())


def test_a9_cache_only_stage_uses_sha_hit_without_m1_upload(tmp_path, monkeypatch):
    from fx.shadow.hosts import Host
    from fx.web import market_cache, optimize_remote

    source = tmp_path / "synthetic-market-object.parquet"
    payload = b"synthetic market cache object"
    source.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    item = market_cache.MarketObject("EURUSD", 2023, source, len(payload), digest, digest)
    host = Host("home", "example.invalid", "worker", tmp_path / "identity", tmp_path / "known_hosts",
                market_cache_only=True)
    monkeypatch.setattr(market_cache, "_transfer_lock", lambda *_args: nullcontext())
    monkeypatch.setattr(market_cache, "_existing", lambda *_args: {digest})
    monkeypatch.setattr(optimize_remote, "_upload",
                        lambda *_args, **_kwargs: pytest.fail("M1 object must never be uploaded"))
    staged = []
    market_cache.stage_objects(host, "jobs/synthetic", [item], threading.Event(),
                               progress=lambda entry, hit: staged.append((entry.sha256, hit)))
    transfer = market_cache.PayloadTransferAccounting([item])
    transfer.record_data(item, True)
    assert staged == [(digest, True)]
    assert transfer.data_bytes_uploaded == transfer.data_objects_uploaded == 0
    assert transfer.data_cache_hit_bytes == len(payload)


def test_remote_result_verifies_opt_in_full_trades_against_compact_result(tmp_path):
    full_trade = {"trade_id": 1, "entry_time": pd.Timestamp("2019-01-02T00:00:00Z"),
                  "exit_time": pd.Timestamp("2019-01-02T01:00:00Z"), "direction": "long",
                  "lots": 0.1, "size_factor": 1.0, "pnl_pips": 2.0, "pnl_usd": 2.0,
                  "entry_price": 1.1, "exit_price": 1.1002, "initial_stop": 1.09, "stop": 1.09,
                  "exit_reason": "target"}
    compact = [{"entry_time": "2019-01-02T00:00:00+00:00",
                "exit_time": "2019-01-02T01:00:00+00:00", "direction": "long", "lots": 0.1,
                "size_factor": 1.0, "pnl_pips": 2.0, "pnl_usd": 2.0,
                "n_partials": 0, "exit_reason": "target"}]
    result = {"trades": compact, "trade_audit": make_trade_audit([full_trade]),
              "n_rejects": 0, "n_decisions": 1, "seconds": 0.1}
    manifest_sha = "4" * 64
    body = json.dumps({"manifest_sha256": manifest_sha, "result": result},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    path = Path(tmp_path) / "result.json"
    path.write_bytes(body)
    payload = {"result_sha256": hashlib.sha256(body).hexdigest()}
    assert remote._read_result(path, payload, manifest_sha,
                               spec=replace(_a9_spec(tmp_path / "spec"), audit_full_trades=True)) == result
