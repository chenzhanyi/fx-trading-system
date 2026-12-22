"""首輪診斷只用合成的既有收據，不啟動篩選或服務。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fx.stratgen.sheet import sheet_sha256


def save(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False))


def frozen(root, code="sample", version=1, kind="B"):
    directory = root / "strategies" / code
    directory.mkdir(parents=True)
    sheet = directory / "規則單.md"
    sheet.write_text(f"# 測試策略\n\n## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n| 代號 | {code} |\n"
                     "| 名稱 | 測試策略 |\n| 品種 | EURUSD |\n| 判定週期 | H1 |\n| 類型 | 日內 |\n")
    identity = {"version": version, "sheet_sha256": sheet_sha256(sheet), "code_sha256": "a" * 64}
    save(directory / "凍結.json", {"code": code, "current": {**identity, "screen_v2": {"classification": kind}}})
    save(directory / "校驗記錄.json", {"code": code, **identity, "passed": True,
                                    "data_range": {"start": "2017-01-01", "end": "2020-01-01"}})
    return directory, identity


def record(directory, ident, *, size=30, net=0.8, lower=-0.25, status="fail", **extra):
    base = {"sample_size": size, "expectancy_pips": net, "lower_bound": lower}
    doc = {"code": directory.name, **ident, "ruleset_id": "two_round_v2", "symbol": "EURUSD", "timeframe": "H1",
           "ranges": {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"]},
           "lineage": {"classification": "B"}, "round1": base, "stopped_at": "1" if status == "fail" else None,
           "first_round_passed": status == "pass", "passed": status == "pass",
           "gates": {"1": {"status": status, "n_trades": size, "threshold_trades": 20,
                           "expectancy_pips": net, "bootstrap": {"lower_bound": lower}}}, **extra}
    save(directory / "篩選記錄.json", doc)
    return doc


def run(root):
    from fx.screen.diagnose import diagnose
    return diagnose(root / "strategies", root / "runs")


def test_reasons_groups_and_gap_use_recorded_identity_and_no_estimated_cost(tmp_path):
    for i in range(10):
        directory, ident = frozen(tmp_path, f"yt_group_{i}")
        record(directory, ident, net=-0.5 if i == 0 else 0.8, size=3 if i == 1 else 30,
               lower=-2 if i == 2 else 0 if i == 3 else -0.25, status="pass" if i == 9 else "fail")
    directory, ident = frozen(tmp_path, "doc_old", version=2)
    record(directory, {**ident, "version": 1, "sheet_sha256": "c" * 64}, net=2, lower=-0.5)
    data = run(tmp_path)
    current, stale = data["cohorts"]["current"], data["cohorts"]["stale"]
    assert (current["count"], stale["count"]) == (10, 1)
    assert current["reasons"] == {"net": 1, "trades": 1, "lower": 7}
    assert stale["reasons"] == {"lower": 1}
    group = current["groups"]["symbol"]["EURUSD"]
    assert (group["sample"], group["failed"], group["failure_rate"], group["small_sample"]) == (10, 9, 0.9, False)
    assert stale["groups"]["strategy_type"]["未知"]["small_sample"]
    assert [r["code"] for r in current["near_misses"]][0] == "yt_group_3"
    assert all(r["code"] not in {"yt_group_1", "yt_group_2"} for r in current["near_misses"])
    assert all(r["gross_pips"] is None and r["cost_pips"] is None for r in data["records"])
    assert {(r["code"], r["version"]) for r in data["tune_only_review"]} == {(r["code"], r["version"]) for r in data["records"]}
    assert data["backlog"][0]["category"] == "stale"


def test_unsafe_period_or_broken_record_never_becomes_an_observed_failure_or_rerun(tmp_path):
    directory, ident = frozen(tmp_path, "outside")
    record(directory, ident, net=1234.987, ranges={"tune": ["2023-01-01", "2024-01-01T00:01:00+00:00"]})
    directory, _ = frozen(tmp_path, "broken")
    (directory / "篩選記錄.json").write_text("{broken")
    directory, ident = frozen(tmp_path, "waiting")
    record(directory, ident, status="pending", cohort={"status": "pending_cohort"})
    # A link to a file outside the record directory must never be followed.
    directory, _ = frozen(tmp_path, "linked")
    (directory / "篩選記錄.json").symlink_to(tmp_path / "strategies/outside/篩選記錄.json")
    data = run(tmp_path)
    assert "1234.987" not in json.dumps(data)
    rows = {r["code"]: r for r in data["records"]}
    assert rows["outside"]["net_pips"] is None
    assert all(rows[k]["reason"] == "data" for k in ("outside", "broken", "linked"))
    assert rows["waiting"]["outcome"] == "pending"
    assert data["cohorts"]["current"]["groups"]["symbol"]["EURUSD"]["sample"] == 0
    assert all(r["code"] == "waiting" for r in data["tune_only_review"])
    assert data["warnings"]


def test_jobs_resolve_retry_by_fingerprints_and_omit_untrusted_messages(tmp_path):
    directory, ident = frozen(tmp_path)
    old = {**ident, "code_sha256": "b" * 64}
    base = {"code": directory.name, **ident}
    jobs = [{**base, "id": "0" * 12, "state": "error", "message": "篩選執行逾時"},
            {**base, **old, "id": "1" * 12, "state": "done"},
            {**base, **old, "id": "2" * 12, "state": "error", "message": "篩選執行逾時"},
            {**base, **old, "id": "3" * 12, "state": "done"},
            {**base, "id": "4" * 12, "state": "error", "message": "工作站未回傳有效回測結果 opaque-content"}]
    save(tmp_path / "runs/_screen/jobs.json", {"schema": 1, "jobs": jobs, "auto_enabled": True})
    data = run(tmp_path)
    errors = {r["id"]: r for r in data["job_errors"]}
    assert len(errors) == 3
    assert errors["0" * 12]["action"] != "completed" and errors["2" * 12]["action"] == "completed"
    assert errors["4" * 12]["cause"] == "invalid_result"
    assert "opaque-content" not in json.dumps(data)
    assert data["backlog"][0]["category"] == "dispatched"


def test_command_and_http_route_display_same_readonly_snapshot(tmp_path, monkeypatch, capsys):
    from fx.cli import main
    from fx.web.server import Handler
    directory, ident = frozen(tmp_path)
    record(directory, ident)
    monkeypatch.setenv("FX_STRATEGIES_DIR", str(directory.parent))
    monkeypatch.setenv("FX_RUNS_DIR", str(tmp_path / "runs"))
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}
    main(["screen-diagnose", "--json"])
    got = json.loads(capsys.readouterr().out)
    main(["screen-diagnose"])
    output = capsys.readouterr().out
    assert all(value in output for value in ("落選原因", "未知", "sample", "差一點", "調參段"))
    h = Handler.__new__(Handler)
    h.server = SimpleNamespace(app=SimpleNamespace(strategies_dir=directory.parent, runs_dir=tmp_path / "runs"))
    h._check_token = lambda: None
    status, view = h._api("GET", "/api/screen/_diagnose", {})
    assert status == 200 and got == view
    assert before == {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}


def test_later_gate_uses_validation_statistics_and_bounds_but_keeps_baseline_costs(tmp_path):
    directory, ident = frozen(tmp_path)
    doc = record(directory, ident, net=1.5, status="pass")
    doc["round1"].update(gross_expectancy_pips=2.0, cost_per_trade_pips=0.4)
    doc.update(stopped_at="5", passed=False, first_round_passed=False)
    doc["gates"]["5"] = {"status": "fail", "n_trades": 20, "threshold_trades": 10,
                          "expectancy_pips": 0.01, "bootstrap": {"lower_bound": -0.3}}
    save(directory / "篩選記錄.json", doc)
    row = run(tmp_path)["records"][0]
    assert (row["net_pips"], row["cost_pips"], row["gross_pips"], row["gate_net_pips"]) == (1.5, 0.4, 2.0, 0.01)
    assert row["gate"] == "5" and row["gap_to_zero_pips"] == 0.3
    del doc["ranges"]["validate"]
    save(directory / "篩選記錄.json", doc)
    row = run(tmp_path)["records"][0]
    assert row["reason"] == "data" and row["gate_net_pips"] is None


def test_tuning_receipts_attribute_failures_and_stalled_handoffs_to_exact_version(tmp_path):
    import hashlib
    import subprocess

    def git(*args):
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid.test", "-C", str(tmp_path), *args],
                       check=True, capture_output=True)

    git("init", "-q")
    entries, stages = [], {}
    for code, phase in (("rejected", "first_batch_fail"), ("stuck", "screen"), ("waiting", "grid"), ("old_tune", "first_batch_fail")):
        directory, ident = frozen(tmp_path, code, version=2 if code == "old_tune" else 1)
        registered = {**ident, "version": 1, "code": code, "core": {"x": [1, 2]}}
        if code == "old_tune":
            registered["sheet_sha256"] = "b" * 64
        entries.append(registered)
        stage = {"phase": phase, "preflight": {k: registered[k] for k in ("sheet_sha256", "code_sha256")},
                 "plateau": {"status": "selected" if code == "stuck" else phase}}
        if code == "stuck":
            stage["screen"] = {**ident, "state": "new", "skipped": 12, "skipped_since": "2000-01-01T00:00:00+00:00"}
        stages[code] = stage
    manifest = {"schema": "tune_batch_manifest_v1", "manifest_id": "diagnosis-fixture", "strategies": entries}
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    rel = "docs/auto-tune/fixture.json"
    save(tmp_path / rel, {**manifest, "manifest_sha256": digest})
    git("add", "--", rel)
    git("commit", "-qm", "fixture")
    checkpoint = tmp_path / ".cache/tune-batch" / digest[:12] / "state.json"
    save(checkpoint, {"manifest_sha256": digest, "manifest_path": rel, "manifest_id": manifest["manifest_id"], "strategies": stages})
    rows = {r["code"]: r["category"] for r in run(tmp_path)["backlog"]}
    assert rows == {"rejected": "tuning_failed", "stuck": "handoff_gap", "waiting": "waiting_tune", "old_tune": "waiting_tune"}
    save(checkpoint.parent / "pause.json", {"requested": True})
    assert next(r["category"] for r in run(tmp_path)["backlog"] if r["code"] == "stuck") == "waiting_screen"
    # Uncommitted/altered manifests may never substantiate a tuning conclusion for this freeze.
    save(tmp_path / rel, {**manifest, "strategies": [], "manifest_sha256": digest})
    altered = run(tmp_path)
    assert not {r["category"] for r in altered["backlog"]} & {"tuning_failed", "handoff_gap"}
    assert altered["warnings"]


def test_identical_version_different_hash_is_historical_and_reads_only_named_rulesheet(tmp_path):
    import subprocess
    directory, original = frozen(tmp_path, "revised", version=1)
    sheet = directory / "規則單.md"
    git = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid.test", "-C", str(tmp_path)]
    for action in (["init", "-q"], ["add", "--", "strategies/revised/規則單.md"], ["commit", "-qm", "historical sheet"]):
        subprocess.run([*git, *action], check=True, capture_output=True)
    sheet.write_text(sheet.read_text().replace("日內", "波段"))
    new = {**original, "sheet_sha256": sheet_sha256(sheet)}
    save(directory / "凍結.json", {"code": "revised", "current": {**new, "screen_v2": {"classification": "B"}}})
    record(directory, original)
    row = run(tmp_path)["records"][0]
    assert row["cohort"] == "stale" and row["strategy_type"] == "日內"


def test_cli_does_not_open_prices_second_round_strategy_programs_or_job_diagnostics(tmp_path):
    import os
    import subprocess
    import sys
    directory, ident = frozen(tmp_path)
    record(directory, ident)
    forbidden = [directory / "strategy.py", tmp_path / "runs/_screen/diagnostics/missing.log",
                 tmp_path / "data/2024.parquet", tmp_path / ".cache/secrets/fake", tmp_path / "family-ledger.sqlite3"]
    for path in forbidden:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("forbidden fixture")
    queue_row = {"id": "f" * 12, "code": directory.name, **ident, "state": "error", "message": "測試錯誤",
                 "diagnostic": str(forbidden[1])}
    save(tmp_path / "runs/_screen/jobs.json", {"schema": 1, "jobs": [queue_row]})
    script = '''import os, sys
from pathlib import Path
forbidden = {Path(p) for p in sys.argv[1:]}
opened = []
def guard(event, args):
    if event == "open" and isinstance(args[0], (str, bytes)) and Path(os.fsdecode(args[0])) in forbidden:
        opened.append(str(args[0]))
        raise AssertionError("forbidden input")
sys.addaudithook(guard)
from fx.cli import main
main(["screen-diagnose", "--json"])
assert not opened, opened
'''
    process = subprocess.run([sys.executable, "-c", script, *map(str, forbidden)], capture_output=True, text=True,
                             env={**os.environ, "FX_STRATEGIES_DIR": str(directory.parent), "FX_RUNS_DIR": str(tmp_path / "runs"),
                                  "PYTHONDONTWRITEBYTECODE": "1"}, check=True)
    assert json.loads(process.stdout)["frozen"] == 1


def test_cost_diagnosis_does_not_infer_missing_cost_or_blame_the_wrong_gate(tmp_path):
    from fx.screen.diagnose import render
    for code, gross, cost in [("offset", 0.7, 1.1), ("negative", -0.2, 0.2), ("missing", None, 1.1),
                               ("wrong", 0.7, 9), ("limited", 0.7, 1.1), ("exhausted", 0.7, 1.1),
                               ("later", 0.7, 1.1), ("invalid", 0.7, False)]:
        directory, ident = frozen(tmp_path, code)
        doc = record(directory, ident, net=-0.4, size=1 if code == "limited" else 30)
        doc["round1"].update(gross_expectancy_pips=gross, cost_per_trade_pips=cost)
        if code == "exhausted":
            doc["gates"]["1"]["balance_depletion"] = {"balance": -1}
        if code == "later":
            doc["gates"]["1"]["status"] = "pass"
            doc["stopped_at"] = "5"
            doc["gates"]["5"] = {"status": "fail", "n_trades": 20, "threshold_trades": 10,
                                  "expectancy_pips": -1.0}
        save(directory / "篩選記錄.json", doc)
    data = run(tmp_path)
    rows = {r["code"]: r for r in data["records"]}
    assert rows["offset"]["cost_effect"] == "offset"
    assert rows["negative"]["cost_effect"] == "nonpositive"
    assert rows["limited"]["reason"] == "trades"
    assert rows["exhausted"]["reason"] == "depleted"
    assert rows["later"]["gate_net_pips"] == -1.0
    assert rows["wrong"]["cost_state"] == "inconsistent"
    assert rows["missing"]["gross_pips"] is None
    assert {r["code"] for r in data["tune_only_review"]} == {"missing", "wrong", "invalid"}
    assert all(r.get("cost_effect") is None for k, r in rows.items() if k not in ("offset", "negative"))
    assert "成本抵銷毛利" in render(data)


def test_screen_detail_costs_only_expose_matched_first_round_numbers(tmp_path, monkeypatch):
    from fx.web.api import screen_detail
    directory, ident = frozen(tmp_path)
    doc = record(directory, ident, net=0)
    doc["round1"].update(gross_expectancy_pips=1, cost_per_trade_pips=1, unrelated="hidden")
    app = SimpleNamespace(strategies_dir=directory.parent)
    monkeypatch.setattr("fx.stratgen.freeze.freeze_status", lambda _: dict(ident, status="frozen", label="已凍結"))

    def detail():
        save(directory / "篩選記錄.json", doc)
        return screen_detail(app, directory.name)[1]["record"]

    assert detail()["baseline_costs"] == dict(net_pips=0, gross_pips=1, cost_pips=1,
                                              cost_state="verified", cost_effect="offset")
    assert "round1" not in detail()
    doc["ranges"]["tune"][1] = "2025-01-01"
    assert detail()["baseline_costs"] is None
    doc["code"] = "different"
    assert "baseline_costs" not in detail()


def test_grid_interruption_requires_a_matching_receipt_before_labelling():
    from fx.screen.diagnose_sources import _grid_interruption
    job, code = "0123456789ab", "abc"
    grid = {"batch_id": "0123456789ac", "client_ref": f"tb-{job}-{code}-grid", "kind": "grid",
            "state": "failed", "message": "遠端工作站傳檔失敗（SCP rc=255, type=connection_timeout）"}
    stage = {"phase": "error", "grid": grid}
    assert _grid_interruption(job, code, stage) == "tune_upload"
    assert _grid_interruption(job, "other", stage) is None
    assert _grid_interruption(job, code, dict(stage, phase="done")) is None
    grid["message"] = "回測未回傳資料"
    assert _grid_interruption(job, code, stage) is None
    grid.update(state="submitted", message="Windows 工作站記憶體不足，已暫停派發這批調優。")
    stage["phase"] = "grid"
    assert _grid_interruption(job, code, stage) == "tune_memory"
    grid["batch_id"] = "../old"
    assert _grid_interruption(job, code, stage) is None
