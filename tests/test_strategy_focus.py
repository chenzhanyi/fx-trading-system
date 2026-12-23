"""Operator-facing catalog decisions from synthetic, disposable evidence."""
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from fx.screen import tune_gate, v2_correlation
from fx.web import strategy_focus as focus
from fx.web.server import Handler


NOW = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)
FIRST = "2026-08-01T00:00:00+00:00"
SECOND = "2026-08-02T00:00:00+00:00"
START = "2026-08-03T00:00:00+00:00"


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def make_server(root):
    settings = {"screen_v2": {"family_ledger": "data/cohorts/ledger.sqlite3", "second_round_audit": "data/cohorts/audit.jsonl",
                              "cohort_dir": "data/cohorts"}}
    return SimpleNamespace(app=SimpleNamespace(strategies_dir=root / "strategies", runs_dir=root / "runs",
                                                data_dir=root / "data"),
                           console=SimpleNamespace(settings=settings, validation_log=root / "validation.log"),
                           live_mounts=SimpleNamespace(_tradable=lambda: {"EURUSD"}))


def make_row(code="alpha", *, lifecycle="frozen"):
    return {"code": code, "freeze": {"status": "frozen", "version": 1, "deps_changed": []},
            "lifecycle": lifecycle, "lifecycle_label": lifecycle, "gen": {"state": "frozen"},
            "verify": {"current": True, "passed": True}, "symbol": "EURUSD", "timeframe": "H1",
            "screen": {"state": "current" if lifecycle == "passed" else "none", "screened_at": FIRST,
                       "ruleset_id": "two_round_v2" if lifecycle == "passed" else None}}


def freeze(root, code="alpha"):
    current = {"version": 1, "sheet_sha256": "a" * 64, "code_sha256": "b" * 64, "deps": {"combined": "c" * 64},
               "screen_v2": {"classification": "B", "family_id": "family",
                             "family_source_evidence": {"references": [{"uri": "notes", "sha256": "a" * 64}],
                                                        "tunable_parameters": True}}}
    write(root / "strategies" / code / "凍結.json", {"current": current})
    return current


def test_terminal_and_unverified_rows_need_no_research_or_shadow_reads(tmp_path, monkeypatch):
    server = make_server(tmp_path)
    monkeypatch.setattr(focus._Evidence, "research", lambda *_: pytest.fail("terminal rows queried the queue"))
    monkeypatch.setattr(focus, "pipeline_ids", lambda *_: pytest.fail("terminal rows opened shadow journals"))
    frozen = freeze(tmp_path)
    write(tmp_path / "strategies/alpha/流程狀態.json", {"tunable_blocked": {
        "version": 1, "code_sha256": frozen["code_sha256"], "reason": "failed"}})
    fail = make_row("tuning_failed")
    freeze(tmp_path, "tuning_failed")
    monkeypatch.setattr(tune_gate, "list_tune_reason_reader", lambda: lambda *args: tune_gate.EXCLUDED_REASON)
    draft = make_row("draft", lifecycle="sheet_only")
    draft["freeze"]["status"] = "unfrozen"
    legacy = make_row("old", lifecycle="historical")
    rows = [make_row(), fail, draft, legacy, make_row("xau_ma_acceptance", lifecycle="passed"),
            dict(make_row("builtin"), builtin=True), dict(make_row("removed"), gen={"state": "eliminated"}),
            dict(make_row("changing"), unstable=True)]
    focus.attach(server, rows)
    assert all(r["focus"]["group"] == "other" for r in rows)
    assert [r["focus"]["subgroup"] for r in rows] == ["待重調", "淘汰", "草稿", "舊版", "示例與驗收", "示例與驗收", "淘汰", "待確認"]


def test_formal_progress_single_fetch_for_many_rows_and_unavailable_owner(tmp_path, monkeypatch):
    server = make_server(tmp_path)
    phases = {"ready": "screen", "retry": "done", "unconfirmed": "done", "invalid": "screen", "held": "held",
              "older_tuning": "waiting", "refused": "first_batch_fail", "moved": "grid"}
    phases.update({f"s_{n}": "pending" for n in range(155)})
    reasons = {code: None if phase in {"screen", "done"} else tune_gate.REASON for code, phase in phases.items()}
    monkeypatch.setattr(tune_gate, "list_tune_reason_reader", lambda: lambda d, v: reasons[d.name])
    rows = [make_row(code) for code in phases]
    next(r for r in rows if r["code"] == "older_tuning")["screen"]["state"] = "stale"
    remote_rows = []
    for row in rows:
        code = row["code"]
        cur = freeze(tmp_path, code)
        remote_rows.append({"code": code, "freeze": dict(row["freeze"], version=2 if code == "moved" else 1),
                            "record_state": row["screen"]["state"], "tune_required": reasons[code],
                            "formal_tuning": {"state": phases[code], "label": "正式調優已登記"}})
    write(server.app.runs_dir / "_screen/jobs.json", {"schema": 1, "jobs": [
        dict(cur, code="retry", id="a" * 12, state="error", message="工作站連線中斷"),
        dict(cur, code="unconfirmed", id="b" * 12, state="done")]})
    server.console.validation_log.write_text(f"time\tinvalid\tv1\t{cur['sheet_sha256']}\t{cur['code_sha256']}\n")
    calls = Counter()
    available = True

    def get(method, path):
        assert (method, path) == ("GET", "/api/screen")
        calls[path] += 1
        return 200, {"strategies": remote_rows}

    server.research = SimpleNamespace(snapshot=lambda: {"available": available, "tune": {}}, request=get)
    focus.attach(server, rows)
    assert calls == {"/api/screen": 1}
    result = {r["code"]: r["focus"] for r in rows}
    assert all(result[f"s_{i}"]["group"] == "tune" for i in range(155))
    assert result["older_tuning"]["group"] == "tune" and result["older_tuning"]["href"].endswith("?view=tuning")
    assert result["ready"]["label"] == "已選參，待正式篩選" and "attention" not in result["ready"]
    assert result["retry"]["group"] == "screen" and result["retry"]["attention"] is True
    assert all(result[c]["group"] == "other" for c in ("unconfirmed", "invalid", "refused", "held", "moved"))
    available = False
    focus.attach(server, rows)
    assert calls == {"/api/screen": 1} and all(r["focus"]["group"] == "other" for r in rows)


def test_resource_pauses_and_verified_recovery_keep_the_formal_next_step(tmp_path):
    row = make_row()
    cur = freeze(tmp_path)
    phase = "grid"
    stage = {"phase": phase, "grid": {"batch_id": "registered"}}
    registry = SimpleNamespace(find=lambda code, current: ((None, None, stage, False), None))
    evidence = SimpleNamespace(registry=registry, validation_uses=set(), server=make_server(tmp_path))
    active = [{"id": "registered", "strategy": "alpha", "version": 1, "status": "paused", "message": "記憶體不足"}]

    def result():
        formal = {"state": phase, "label": "調優執行異常" if phase == "error" else "首輪網格調優"}
        return focus._formal(row, cur, tune_gate.REASON, formal, active, evidence)

    assert result()["group"] == "tune" and result()["attention"] and "記憶體" in result()["reason"]
    active[0]["id"] = "unrelated_research"
    assert "attention" not in result()
    phase = stage["phase"] = "error"
    assert result()["group"] == "other" and result()["attention"]
    stage["resume"] = {"phase": "grid", "job": "grid"}
    assert result()["group"] == "tune" and result()["attention"]


def test_frozen_generation_detail_uses_only_the_matching_formal_receipt(tmp_path, monkeypatch):
    from fx.stratgen import freeze as freezing
    from fx.web.api import ApiError, App
    from fx.web.console import Console

    server = make_server(tmp_path)
    directory = server.app.strategies_dir / "alpha"
    current = freeze(tmp_path)
    sheet = ("## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n| 代號 | alpha |\n| 版本 | 1 |\n"
             "| 品種 | EURUSD |\n| 判定週期 | M15 |\n")
    (directory / "規則單.md").write_text(sheet)
    (directory / "strategy.py").write_text("# test strategy\n")
    current["sheet_sha256"], current["code_sha256"] = freezing.current_hashes(directory)
    write(directory / "凍結.json", {"code": "alpha", "current": current})
    write(directory / "校驗記錄.json", {**current, "passed": True, "n_trades": 0})
    state = {"code": "alpha", "state": "frozen", "updated": FIRST, "state_note": "已凍結 v1"}
    write(directory / "流程狀態.json", state)
    detail = {**state, "sheet": sheet, "steps": [{"step": "freeze", "message": "已凍結 v1"}]}
    server.gen = SimpleNamespace(detail=lambda _: deepcopy(detail))
    server.app = App(server.app.runs_dir, server.app.data_dir, {}, {}, {}, strategies_dir=directory.parent)
    server.console = Console(server.app, settings={}, validation_log=tmp_path / "validation.log")
    handler = object.__new__(Handler)
    handler.server = server
    reads, tune_reason = [], tune_gate.REASON
    monkeypatch.setattr(tune_gate, "list_tune_reason_reader", lambda: lambda *_: tune_reason)
    receipt = {"code": "alpha", **current, "state": "scan", "label": "非核心參數掃描"}

    def research(method, path):
        assert (method, path) == ("GET", "/api/screen/alpha/tuning")
        reads.append(path)
        if isinstance(receipt, Exception):
            raise receipt
        return 200, receipt

    server.research = SimpleNamespace(request=research, snapshot=lambda: {"available": True})

    def view():
        status, result = handler._gen("GET", "/api/gen/alpha")
        assert status == 200 and result["state_note"] == detail["state_note"] and result["steps"] == detail["steps"]
        return result["formal_progress"]

    scanning = view()
    assert scanning["label"] == "非核心參數掃描" and len(reads) == 1
    assert not scanning["can_explore"]
    tune_reason = tune_gate.EXCLUDED_REASON
    eliminated = view()
    assert eliminated["version"] == 1 and eliminated["subgroup"] == "淘汰" and eliminated["href"].endswith("?view=tuning")
    assert (eliminated["symbol"], eliminated["timeframe"]) == ("EURUSD", "M15")
    assert eliminated["can_explore"] is True
    write(directory / "校驗記錄.json", {**current, "passed": True, "code_sha256": "a" * 64})
    assert view()["can_explore"] is False
    write(directory / "校驗記錄.json", {**current, "passed": True})
    assert len(reads) == 1  # The verified exclusion receipt is already available locally.
    tune_reason = None
    receipt.update(state="screen", label="待送正式篩選")
    assert view()["label"] == "已選參，待正式篩選"
    matched = receipt
    for field, bad in (("version", 2), ("code_sha256", "f" * 64), ("sheet_sha256", "f" * 64), ("code", "other")):
        receipt = {**matched, field: bad}
        assert view()["subgroup"] == "待確認"
    receipt = ApiError(503, "研究服務中斷")
    assert view()["subgroup"] == "待確認"
    detail["sheet"] = sheet.replace("| 版本 | 1 |", "| 版本 | 2 |")
    assert view() is None
    detail["sheet"] = sheet
    write(directory / "流程狀態.json", {**state, "state": "queued"})
    assert view() is None
    write(directory / "流程狀態.json", state)

    def change_during_read(*_):
        write(directory / "流程狀態.json", {**state, "updated": SECOND})
        return 200, matched

    server.research.request = change_during_read
    assert view() is None


def test_manual_tuning_requires_current_adjustable_version_and_final_decision(tmp_path):
    row = dict(make_row(), has_code=True, focus={"group": "other", "subgroup": "淘汰"})
    frozen = freeze(tmp_path)
    assert focus._manual_tuning_available(row, frozen)
    for flag in ("simulation_unverified", "trades_conflict", "deps_changed"):
        assert not focus._manual_tuning_available(dict(row, freeze={flag: True}), frozen)
    for subgroup in ("待確認", "舊版", "示例與驗收"):
        assert not focus._manual_tuning_available(dict(row, focus={"group": "other", "subgroup": subgroup}), frozen)
    evidence = frozen["screen_v2"]["family_source_evidence"]
    frozen["screen_v2"]["source_evidence"] = dict(evidence, tunable_parameters=False, historical_tuning=True)
    assert not focus._manual_tuning_available(row, frozen)
    frozen["screen_v2"]["source_evidence"] = {"tunable_parameters": True}
    assert not focus._manual_tuning_available(row, frozen)


@pytest.mark.parametrize(("phase", "status"), [("grid", "paused"), ("error", "failed")])
def test_strategy_focus_reports_blocked_retry_from_matching_formal_grid(tmp_path, phase, status):
    row, cur = make_row(), freeze(tmp_path)
    grid = {"batch_id": "c" * 12, "client_ref": "tb-aaaaaaaaaaaa-alpha-grid"}
    stage = {"phase": phase, "grid": grid, "resume": {"phase": "grid", "job": "grid"}}
    registry = SimpleNamespace(find=lambda *_: ((None, None, stage, False), None))
    evidence = SimpleNamespace(registry=registry, validation_uses=set(), server=make_server(tmp_path))
    reason = "調參行情已更新，原批次無法接續。"
    progress = {"id": grid["batch_id"], "client_ref": grid["client_ref"], "status": status,
                "memory": False, "retry_blocked_reason": reason}
    formal = {"state": phase, "label": "首輪網格調優", "grid_progress": progress}
    active = [{"strategy": "alpha", "id": grid["batch_id"], "version": 1, "status": "paused", "message": "記憶體不足"}]

    def result():
        return focus._formal(row, cur, tune_gate.REASON, formal, active, evidence)

    assert result() == {"group": "tune", "label": "原調優批次無法接續", "reason": reason, "attention": True,
                        "href": "#/screen/alpha?view=tuning", "action": "查看正式調優"}
    grid["client_ref"] = "tb-bbbbbbbbbbbb-alpha-grid"
    assert result()["subgroup"] == "待確認" and reason not in result()["reason"]


def candidate(root, row, cur):
    d = root / "strategies" / row["code"]
    rule = "d" * 64
    pointer = {"rules_hash": rule, "symbol": "EURUSD", "classification": "B", "candidate": True, "status": "candidate"}
    member = dict(pointer, code=row["code"], family_id="family", version_id=f"{row['code']}:v1", statistical_passed=True,
                  sheet_sha256=cur["sheet_sha256"], code_sha256=cur["code_sha256"])
    artifact = {"schema_version": 1, "rules_hash": rule, "classification": "B", "symbol": "EURUSD", "members": [member]}
    artifact["cohort_id"] = hashlib.sha256(v2_correlation._json(artifact).encode()).hexdigest()
    write(root / "data/cohorts/EURUSD-B.json", artifact)
    rec = dict(member, version=1, ruleset_id="two_round_v2", first_round_passed=True, passed=True, screened_at=FIRST,
               cohort=dict(pointer, cohort_id=artifact["cohort_id"]))
    write(d / "篩選記錄.json", rec)


def reserve(root, *, complete=True):
    dbpath = root / "data/cohorts/ledger.sqlite3"
    with closing(sqlite3.connect(dbpath)) as db, db:
        db.executescript("""
            CREATE TABLE versions(strategy_code, version_id, symbol, family_id);
            INSERT INTO versions VALUES ('alpha','alpha:v1','EURUSD','family');
            CREATE TABLE holdout_reservations(version_id, symbol, family_id, reservation_id, status);
            INSERT INTO holdout_reservations VALUES ('alpha:v1','EURUSD','family','r1','consumed');
        """)
    if complete:
        write(root / "data/cohorts/audit.jsonl", {"event": "complete", "holdout": {"passed": True},
              "reservation_id": "r1", "version_id": "alpha:v1", "symbol": "EURUSD", "family_id": "family",
              "completed_at": SECOND})


def pipeline(root, cfg, status):
    d = root / "data/shadow" / cfg["id"]
    d.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(d / "ledger.sqlite3")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS pipeline(id INTEGER PRIMARY KEY, config TEXT, status TEXT)")
        db.execute("INSERT OR REPLACE INTO pipeline VALUES(1, ?, ?)", (json.dumps(cfg), json.dumps(status)))


@pytest.fixture
def passed(tmp_path, monkeypatch):
    from fx.shadow import runner
    server = make_server(tmp_path)
    monkeypatch.setenv("FX_SHADOW_DIR", str(tmp_path / "data/shadow"))
    monkeypatch.setattr(focus, "registration_symbols", lambda: {})
    row, cur = make_row(lifecycle="passed"), freeze(tmp_path)
    monkeypatch.setattr(runner, "check_registrable", lambda *args, **kwargs: ({}, cur, "EURUSD", "H1"))
    candidate(tmp_path, row, cur)
    cfg = {"id": "pipe", "strategy": "alpha", "version": 1, "symbol": "EURUSD", "timeframe": "H1", "simulated": False,
           "source": "broker-demo", "start": START, "sheet_sha256": cur["sheet_sha256"], "code_sha256": cur["code_sha256"],
           "deps_sha256": cur["deps"]["combined"]}
    now = NOW - timedelta(minutes=1)
    status = {"state": "current", "as_of": NOW.isoformat(), "last_bar_time": now.isoformat()}

    def result():
        evidence = focus._Evidence(server)
        evidence.now = NOW
        return focus._after_first(row, cur, evidence)

    return result, cfg, status


def test_record_cohort_and_second_round_verdict_are_required(passed, tmp_path):
    result, _, _ = passed
    assert result()["group"] == "screen"
    assert not (tmp_path / "data/cohorts/.EURUSD-B.lock").exists()
    reserve(tmp_path, complete=False)
    assert result()["group"] == "other"
    f = tmp_path / "data/cohorts/EURUSD-B.json"
    artifact = json.loads(f.read_text())
    artifact["members"] = []
    write(f, artifact)
    assert result()["label"] == "首輪候選資格待核對"


def test_observations_ignore_simulations_and_flag_stale_or_mismatched_pipes(passed, tmp_path):
    result, cfg, status = passed
    reserve(tmp_path)
    assert result()["group"] == "shadow"
    for test_cfg in [dict(cfg, id="test-drill"), dict(cfg, id="sim", simulated=True), dict(cfg, id="legacy", version=2)]:
        pipeline(tmp_path, test_cfg, status)
    assert result()["label"] == "可進影子"
    pipeline(tmp_path, cfg, status)
    assert (result()["group"], result()["href"]) == ("observing", "#/shadow/pipe")
    for invalid_status in [dict(status, state="stale"), dict(status, last_bar_time=START),
                           dict(status, as_of=(NOW + timedelta(days=1)).isoformat())]:
        pipeline(tmp_path, cfg, invalid_status)
        assert result()["subgroup"] == "待確認"
    pipeline(tmp_path, dict(cfg, sheet_sha256="e" * 64), status)
    assert result()["group"] == "other"


def test_current_daily_mount_checks_ignore_extra_preview_policy_and_expire(passed, tmp_path):
    result, cfg, status = passed
    reserve(tmp_path)
    pipeline(tmp_path, cfg, status)
    cutoff = NOW - timedelta(hours=3)
    checks = [{"key": k, "passed": True} for k in ("frozen", "screen", "holdout", "shadow", "symbol")]
    checks.append({"key": "allowlist", "passed": False})
    proof = {"family": "family", "reservation_id": "r1", "program_sha256": cfg["code_sha256"],
             "engine_sha256": cfg["deps_sha256"], "audit_sha256": "d" * 64, "shadow_sha256": "e" * 64,
             "as_of": (cutoff - timedelta(minutes=1)).isoformat()}
    item = {"pipeline": cfg["id"], "strategy": "alpha:v1", "symbol": "EURUSD", "evidence": proof,
            "checks": checks, "passed": False}
    report = {"mode": "preview_only", "cutoff": cutoff.isoformat(), "slot": cutoff.date().isoformat(), "candidates": [item]}
    filename = tmp_path / "data/auto_real_preview/2026-12-17.json"
    write(filename, report)
    assert (result()["group"], result()["label"]) == ("live", "可評估實盤")
    for bad in (dict(proof, reservation_id="old"), dict(proof, as_of=FIRST), dict(proof, program_sha256="0" * 64)):
        write(filename, dict(report, candidates=[dict(item, evidence=bad)]))
        assert result()["group"] == "observing"
    write(filename, dict(report, slot="2026-12-16", cutoff=(cutoff - timedelta(days=1)).isoformat()))
    assert result()["group"] == "observing"
    write(filename, dict(report, candidates=[dict(item, checks=checks[1:])]))
    assert result()["group"] == "observing"
    write(filename, dict(report, candidates=[None]))
    assert result()["group"] == "observing"


def test_catalog_preview_and_detail_have_identical_focus_contract(tmp_path):
    server = make_server(tmp_path)
    row = dict(make_row("ma_cross"), builtin=True)
    read_modes = []

    def catalog(lint_mode="full", runs=None):
        if lint_mode == "skip":
            assert runs == []
        read_modes.append(lint_mode)
        return 200, {"strategies": [deepcopy(row)]}

    server.console.strategies = catalog
    server.console.strategy_detail = lambda _: (200, deepcopy(row))
    handler = object.__new__(Handler)
    handler.server = server
    preview = handler._console("GET", "/api/strategies", {"view": "preview"})[1]["strategies"][0]
    full = handler._console("GET", "/api/strategies", {})[1]["strategies"][0]
    detail = handler._console("GET", "/api/strategies/ma_cross", {})[1]
    light = handler._console("GET", "/api/strategies", {"view": "focus"})[1]["strategies"][0]
    assert read_modes == ["cached", "full", "skip"]
    assert preview["focus"] == full["focus"] == light["focus"] == detail["focus"]
    assert set(light) == {"code", "name", "symbol", "timeframe", "focus", "regenerated_from"}
    assert {"group", "label", "reason", "href", "action"} <= detail["focus"].keys()
