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
from fx.screen.remote_worker import (configure_worker_cot_cache, frozen_identity,
                                     validate_spec, verify_worker_eligibility_authority, compute)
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
    # Rules revision 2: A's first batch is the six-year b_tune window only.
    start = pd.Timestamp(intervals["b_tune"]["start"]).tz_convert("UTC")
    end = pd.Timestamp(intervals["b_tune"]["end_exclusive"]).tz_convert("UTC")
    v_start = pd.Timestamp(intervals["b_validate"]["start"]).tz_convert("UTC")
    v_end = pd.Timestamp(intervals["b_validate"]["end_exclusive"]).tz_convert("UTC")
    segments = {"tune": [start.isoformat(), end.isoformat()],
                "validate": [v_start.isoformat(), v_end.isoformat()],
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
    assert end == pd.Timestamp("2021-01-01T00:00:00Z")
    validate_spec(spec, spec.segments, config.symbols(), a9_enabled=True)
    # The revision-1 nine-year development interval is no longer an accepted A9 run.
    with pytest.raises(ValueError, match="官方 A 類第一批區間"):
        validate_spec(replace(spec, end="2024-01-01T00:00:00+00:00"), config.settings()["segments"],
                      config.symbols(), a9_enabled=True)
    # A validation-segment run (non-cacheable) is never accepted under the A9 contract.
    with pytest.raises(ValueError, match="官方 A 類第一批區間"):
        validate_spec(replace(spec, start="2021-01-01T00:00:00+00:00", end="2024-01-01T00:00:00+00:00",
                              cacheable=False), config.settings()["segments"], config.symbols(), a9_enabled=True)
    with pytest.raises(ValueError, match="尚未啟用"):
        validate_spec(spec, config.settings()["segments"], config.symbols(), a9_enabled=False)
    with pytest.raises(ValueError, match="官方 A 類第一批區間"):
        validate_spec(replace(spec, end="2020-12-31T23:59:00Z"), config.settings()["segments"],
                      config.symbols(), a9_enabled=True)
    with pytest.raises(ValueError, match="官方 A 類第一批區間"):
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


def test_remote_worker_only_resolves_pinned_cot_cache_for_bound_strategy(tmp_path, monkeypatch):
    worker_root = tmp_path / ".fx-shadow-worker"
    job = worker_root / "jobs" / "job-a"
    code_dir = tmp_path / "project" / "strategies" / "plain"
    job.mkdir(parents=True)
    code_dir.mkdir(parents=True)
    (code_dir / "凍結.json").write_text('{"current":{}}', encoding="utf-8")
    monkeypatch.setenv("FX_COT_DATA_DIR", "preserved-for-ordinary-task")
    assert configure_worker_cot_cache(job, code_dir) is None
    assert __import__("os").environ["FX_COT_DATA_DIR"] == "preserved-for-ordinary-task"
    assert not (worker_root / "cache").exists()

    (code_dir / "凍結.json").write_text(
        '{"current":{"cot_binding":{"cot_live_feed_id":"' + "a" * 64 + '"}}}',
        encoding="utf-8")
    resolved = configure_worker_cot_cache(job, code_dir)
    assert resolved == worker_root / "cache" / "cot"
    assert __import__("os").environ["FX_COT_DATA_DIR"] == str(resolved)
    assert not resolved.exists()  # cache identity is selected; no fetch or data creation

    (worker_root / "cache").symlink_to(tmp_path / "outside", target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic link"):
        configure_worker_cot_cache(job, code_dir)


def test_worker_frozen_cot_authority_matches_deployed_registry_and_artifact(tmp_path, monkeypatch):
    worker_root = tmp_path / ".fx-shadow-worker"
    job = worker_root / "jobs" / "job-cot"
    project = job / "project"
    code_dir = project / "strategies" / "cot_probe"
    code_dir.mkdir(parents=True)
    freeze = {"current": {"cot_binding": {"eligibility_manifest_sha256": ""}}}
    manifest = {"schema": "fx-cot-eligibility-v1", "entries": {}}
    manifest["manifest_sha256"] = hashlib.sha256(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                   allow_nan=False).encode("utf-8")).hexdigest()
    freeze["current"]["cot_binding"]["eligibility_manifest_sha256"] = manifest["manifest_sha256"]
    (code_dir / "凍結.json").write_text(json.dumps(freeze), encoding="utf-8")

    registry = {"schema": "fx-cot-eligibility-registry-v1",
                "current_manifest_sha256": manifest["manifest_sha256"],
                "reviewed_manifest_sha256s": [manifest["manifest_sha256"]]}
    registry["registry_sha256"] = hashlib.sha256(
        json.dumps(registry, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                   allow_nan=False).encode("utf-8")).hexdigest()
    for config_root in (worker_root / "config", project / "config"):
        cot_root = config_root / "cot"
        history = cot_root / "eligibility-history"
        history.mkdir(parents=True)
        (cot_root / "eligibility-registry.json").write_text(
            json.dumps(registry, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        (history / f"{manifest['manifest_sha256']}.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True), encoding="utf-8")

    receipt = verify_worker_eligibility_authority(job, project, code_dir)
    assert receipt == {"registry_sha256": hashlib.sha256(
        (worker_root / "config" / "cot" / "eligibility-registry.json").read_bytes()).hexdigest(),
        "eligibility_manifest_sha256": manifest["manifest_sha256"]}

    (project / "config" / "cot" / "eligibility-registry.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="differs from the deployed worker registry"):
        verify_worker_eligibility_authority(job, project, code_dir)


def test_remote_worker_compute_checks_bundle_against_installed_registry(tmp_path, monkeypatch):
    import os
    from dataclasses import asdict
    import fx.screen.remote_worker as worker
    import fx.screen.runs as runs

    worker_root = tmp_path / ".fx-shadow-worker"
    root = worker_root / "jobs" / "job-compute"
    project = root / "project"
    code_dir = project / "strategies" / "cot_compute_probe"
    code_dir.mkdir(parents=True)
    segments = config.settings()["segments"]
    start = pd.Timestamp(segments["tune"][0], tz="UTC")
    end = start + pd.Timedelta(days=1)
    cot_manifest = {"schema": "fx-cot-eligibility-v1", "entries": {}}
    cot_manifest["manifest_sha256"] = hashlib.sha256(
        json.dumps(cot_manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                   allow_nan=False).encode("utf-8")).hexdigest()
    binding = {"eligibility_manifest_sha256": cot_manifest["manifest_sha256"]}
    (code_dir / "凍結.json").write_text(json.dumps({"current": {"cot_binding": binding}}), encoding="utf-8")
    registry = {"schema": "fx-cot-eligibility-registry-v1",
                "current_manifest_sha256": cot_manifest["manifest_sha256"],
                "reviewed_manifest_sha256s": [cot_manifest["manifest_sha256"]]}
    registry["registry_sha256"] = hashlib.sha256(
        json.dumps(registry, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                   allow_nan=False).encode("utf-8")).hexdigest()
    for config_root in (worker_root / "config", project / "config"):
        cot_root = config_root / "cot"
        history = cot_root / "eligibility-history"
        history.mkdir(parents=True)
        (cot_root / "eligibility-registry.json").write_text(
            json.dumps(registry, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        (history / f"{cot_manifest['manifest_sha256']}.json").write_text(
            json.dumps(cot_manifest, ensure_ascii=False, sort_keys=True), encoding="utf-8")

    symbols = config.symbols()
    system = core.system_sha256()
    spec = RunSpec(code=code_dir.name, code_dir=str(code_dir), sheet_sha256="a" * 64,
        code_sha256="b" * 64, deps_combined=system["deps_combined"], symbol="EURUSD",
        spec=symbols["EURUSD"], timeframe="H1", start=start.isoformat(), end=end.isoformat(),
        params={}, cost_mode="data", spread_pips=None, slippage_pips=0.0, lots=0.1,
        warmup_days=0, data_dir=str(project / "data"), segments=segments, initial_balance=10000.0,
        system_combined=system["combined"])
    request = {key: value for key, value in asdict(spec).items() if key not in ("code_dir", "data_dir")}
    market = pd.DataFrame({"time": [start]}).to_parquet(index=False)
    digest = hashlib.sha256(market).hexdigest()
    cache_file = worker_root / "cache" / f"{digest}.parquet"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_bytes(market)
    manifest = {"protocol": "screen-v1", "request": request, "freeze": {"test": True},
                "data_files": [{"year": start.year, "sha256": digest}]}
    monkeypatch.setattr(worker, "frozen_identity", lambda _spec: {"test": True})
    monkeypatch.setattr(runs, "execute", lambda *_args, **_kwargs: {
        "trades": [], "n_rejects": 0, "n_decisions": 0, "seconds": 0.0})

    result = compute(root, manifest, "m" * 64)
    assert result["manifest_sha256"] == "m" * 64
    assert json.loads((root / "result.json").read_text())["result"]["trades"] == []

    (project / "config" / "cot" / "eligibility-registry.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="differs from the deployed worker registry"):
        compute(root, manifest, "m" * 64)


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


def test_cot_bundle_carries_only_the_frozen_reviewed_eligibility_artifact(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fx.data import cot
    from fx.inbox import cot_eligibility
    from fx.inbox.ingest import SourceArchive

    spec = _a9_spec(tmp_path)
    manifest = {"schema": cot_eligibility.SCHEMA, "entries": {}}
    manifest["manifest_sha256"] = hashlib.sha256(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                   allow_nan=False).encode("utf-8")).hexdigest()
    binding = {"cot_data_manifest_sha256": "a" * 64,
               "eligibility_manifest_sha256": manifest["manifest_sha256"]}
    freeze_path = Path(spec.code_dir) / "凍結.json"
    frozen = json.loads(freeze_path.read_text(encoding="utf-8"))
    frozen["current"]["cot_binding"] = binding
    freeze_path.write_text(json.dumps(frozen, ensure_ascii=False), encoding="utf-8")
    source_root = tmp_path / "source-data"
    receipt = SourceArchive(source_root / "source_archive").put(
        b"Original idea requiring COT", filename="original.md")
    state = {"source_capture": {"kind": "inbox", "key": "doc-1234567890:I01",
        "fingerprint": "fp", "raw_sha256": receipt["sha256"], "archive": receipt,
        "cot_binding": binding}, "origin": {"cot_binding": binding}}
    (Path(spec.code_dir) / "流程狀態.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(config, "data_dir", lambda: source_root)
    monkeypatch.setattr(cot_eligibility, "verify_source_binding", lambda *_args: True)
    registry_root = tmp_path / "trusted-config"
    registry_cot = registry_root / "cot"
    (registry_cot / "eligibility-history").mkdir(parents=True)
    (registry_root / "settings.yaml").write_text(
        yaml.safe_dump(config.settings(), allow_unicode=True), encoding="utf-8")
    (registry_root / "symbols.yaml").write_text(
        yaml.safe_dump(config.symbols(), allow_unicode=True), encoding="utf-8")
    registry_body = {"schema": cot_eligibility.REGISTRY_SCHEMA,
                     "current_manifest_sha256": manifest["manifest_sha256"],
                     "reviewed_manifest_sha256s": [manifest["manifest_sha256"]]}
    registry_body["registry_sha256"] = hashlib.sha256(
        json.dumps(registry_body, ensure_ascii=False, sort_keys=True,
                   separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
    (registry_cot / "eligibility-registry.json").write_text(
        json.dumps(registry_body, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    (registry_cot / "eligibility-history" / f"{manifest['manifest_sha256']}.json").write_text(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_DIR", registry_root)
    monkeypatch.setattr(cot_eligibility, "reviewed_eligibility_manifest_sha256s",
                        lambda: (manifest["manifest_sha256"],))
    monkeypatch.setattr(cot.CotStore, "from_manifest_sha",
                        classmethod(lambda _cls, _root, digest, **_kwargs:
                                    SimpleNamespace(manifest_sha256=digest)))
    monkeypatch.setattr(cot_eligibility, "load_manifest",
                        lambda *, expected_sha256: manifest if expected_sha256 == manifest["manifest_sha256"] else None)

    archive = tmp_path / "cot-bundle.zip"
    remote._make_bundle(archive, spec)
    import zipfile
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        auth_path = f"config/cot/eligibility-history/{manifest['manifest_sha256']}.json"
        assert auth_path in names
        assert "config/cot/eligibility-registry.json" in names
        assert bundle.read("config/cot/eligibility-registry.json") == (
            registry_cot / "eligibility-registry.json").read_bytes()
        assert not any(name.startswith("data/cot/") for name in names)
        assert f"strategies/{spec.code}/流程狀態.json" in names
        assert f"data/source_archive/{receipt['archive_ref']}" in names
        assert bundle.read(f"data/source_archive/{receipt['archive_ref']}") == b"Original idea requiring COT"
        assert json.loads(bundle.read(auth_path)) == manifest


@pytest.mark.usefixtures("historical_class_a_screening")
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
        spec = core._spec(ctx_by_class["A"], target, "tune", target.defaults, "data", None,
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
    assert seen[0].start.startswith("2015-01-01") and seen[0].end.startswith("2021-01-01")


@pytest.mark.usefixtures("historical_class_a_screening")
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


@pytest.mark.usefixtures("historical_class_a_screening")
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
               for year in range(2015, 2021) if year != 2018]
    monkeypatch.setattr(market_cache, "market_objects", lambda *_args, **_kwargs: objects)
    monkeypatch.setattr(market_cache, "stage_objects",
                        lambda *_args, **_kwargs: pytest.fail("missing year must fail before staging"))
    with pytest.raises(ValueError, match="缺少 A 類第一批區間的正式行情年度"):
        remote_module.run_remote(host, spec, cancel_event=threading.Event())


def test_a9_worker_sees_only_the_authorized_warmup_and_tune_rows(tmp_path, monkeypatch, m1_factory):
    from dataclasses import asdict
    import shutil
    from fx.data import store
    from fx.screen import runs
    from fx.screen.remote_worker import a9_required_years
    from fx.web import market_prewarm

    spec = _a9_spec(tmp_path)
    spec = replace(spec, warmup_days=283, screen_authorization={**spec.screen_authorization, "warmup_days": 283})
    settings = {**config.settings(), "screen_v2": {"remote_a9_enabled": True}}
    monkeypatch.setattr(config, "settings", lambda: settings)
    warm, end = validate_spec(spec, settings["segments"], config.symbols(), a9_enabled=True)
    local = store.m1_dir(spec.data_dir, spec.symbol)
    local.mkdir(parents=True)
    for year in spec.data_years():
        rows = [pd.Timestamp(year=year, month=1, day=2, tz="UTC")]
        if year == warm.year:
            rows.append(warm)
        if year == end.year - 1:
            rows.extend([end - pd.Timedelta(minutes=1), end])
        m1_factory(rows).to_parquet(local / f"{year}.parquet", index=False)
    root = tmp_path / "station" / "jobs" / "case"
    cache = root.parent.parent / "cache"
    cache.mkdir(parents=True)
    with monkeypatch.context() as local_cache:
        local_cache.setattr(config, "ROOT", tmp_path)
        files = remote._assigned_files(spec, settings, warm, end, threading.Event())
        policy = market_prewarm._windows(settings)
        prewarmed, _ = market_prewarm._objects(spec.data_dir, [spec.symbol], policy, threading.Event())
        for item in prewarmed:
            shutil.copyfile(item.path, cache / f"{item.sha256}.parquet")
    shutil.copytree(spec.code_dir, root / "project" / "strategies" / spec.code)
    manifest = {"protocol": "screen-v1", "request": {key: value for key, value in asdict(spec).items()
                if key not in ("code_dir", "data_dir")}, "freeze": frozen_identity(spec),
                "data_files": [item.manifest_item() for item in files]}
    def check_rows(worker_spec, *, market_workspace):
        actual = store.read_m1(worker_spec.data_dir, worker_spec.symbol)
        assert actual.time.min() == warm and actual.time.max() == end - pd.Timedelta(minutes=1)
        assert set(actual.time.dt.year) == set(spec.data_years())
        return {"trades": [], "n_rejects": 0, "n_decisions": 0, "seconds": 0.0}
    monkeypatch.setattr(runs, "execute", check_rows)
    assert compute(root, manifest, "f" * 64)["manifest_sha256"] == "f" * 64
    assert end.year in a9_required_years(replace(spec, end=(end + pd.Timedelta(days=1)).isoformat()))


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


@pytest.mark.parametrize("kind", ["A", "B"])
def test_class_validation_missing_cache_leaves_qualification_unused(tmp_path, monkeypatch,
                                                                   historical_class_a_screening, kind):
    from fx.screen import v2
    from fx.shadow.hosts import Host
    from fx.web import market_cache

    directory = make_strategy(tmp_path / "strategies", "preflight_case")
    frozen = _freeze_v2(directory, "cache-family", kind)
    settings = {**config.settings(), "screen_v2": {
        "family_ledger": str(tmp_path / "families.sqlite3"), "remote_a9_enabled": True}}
    monkeypatch.setattr(config, "settings", lambda: settings)
    data = tmp_path / "data"
    year = data / "m1" / "EURUSD" / "2021.parquet"
    year.parent.mkdir(parents=True)
    pd.DataFrame({"time": [pd.Timestamp("2021-01-04", tz="UTC")]}).to_parquet(year, index=False)
    host = Host("synthetic", "example.invalid", "worker", tmp_path / "identity", tmp_path / "known",
                market_cache_only=True)
    monkeypatch.setenv("FX_SCREEN_WORKER", host.id)
    monkeypatch.setattr(remote, "assigned_host", lambda worker: host)
    monkeypatch.setattr(market_cache, "_existing", lambda *_args: set())
    def after_gates(targets, ctx, *, authorize_validation_fn, **kw):
        authorize_validation_fn(targets)
        pytest.fail("validation cannot start with a missing market object")
    monkeypatch.setattr(v2, "screen_v2", after_gates)
    log = tmp_path / "validation.log"
    ctx = core.make_ctx(data_dir=data, cache_dir=tmp_path / "cache", workers=1, progress=lambda *_: None)
    with pytest.raises(RuntimeError, match="快取缺少.*EURUSD/2021"):
        core.screen([directory], ctx=ctx, rules_submission=_v2_snapshot(), validation_log=log, request_id="test")
    assert not log.exists()
    assert not core.validation_pending_path(log, directory.name, frozen["sheet_sha256"], frozen["code_sha256"]).exists()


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
