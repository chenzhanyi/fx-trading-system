"""Research receipts can nominate one case. Only the native independent screening result qualifies it."""

from contextlib import closing
import json
import shutil
import sqlite3
from types import SimpleNamespace
from threading import RLock

import pytest

from fx.operations import tune_batch
from fx.web import research_promotion as promo
from fx.web.api import ApiError
from test_formal_tuning_dispatch import add_frozen, commit_strategies

BID = "a" * 12
CODE = "nominee"


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(promo._bytes(data))


@pytest.fixture
def project(tmp_path, monkeypatch):
    d = add_frozen(tmp_path / "strategies", CODE)
    current = json.loads((d / "凍結.json").read_text())["current"]
    ver = d / "校驗記錄.json"
    data = json.loads(ver.read_text())
    data["version"] = 1
    put(ver, data)
    commit_strategies(tmp_path)
    base = {"entry_hour": 8, "stop_pips": 20.0, "hold": 1}
    ident = promo._identity(current)
    batch = {
        "id": BID,
        "strategy": CODE,
        **ident,
        "basis": "usd",
        "mode": "manual_deep",
        "status": "done",
        "market_files": {"2019": [100, 200]},
        "start": "2019-01-01",
        "end": "2019-02-01",
        "cases": [],
    }
    pack = tmp_path / "runs/_optimization" / BID
    shutil.copytree(d, pack / "strategies" / CODE)
    for num, entry in enumerate((8, 10), 1):
        params = {**base, "entry_hour": entry}
        tag = f"opt-{BID}-{num:02d}"
        rid = "20190101-" + tag
        request = {
            "strategy": CODE,
            "symbol": "EURUSD",
            "tf": "H1",
            "start": batch["start"],
            "end": batch["end"],
            "params": params,
            "cost": "data",
            "slippage": 0,
            "spread": None,
            "sizing": "risk",
            "size": 1,
            "balance": 10000,
        }
        p = {
            "run_id": rid,
            "tag": tag,
            "strategy_key": CODE,
            "strategy_freeze": ident,
            "symbol": "EURUSD",
            "timeframe": "H1",
            "start": batch["start"],
            "end": batch["end"],
            "strategy_params": params,
            "sizing": "risk",
            "risk_pct": 1,
            "lots": None,
            "initial_balance": 10000,
            "cost_model": "data",
            "slippage_pips": 0,
            "spread_pips": None,
            "holdout": False,
            "entrypoint": "optimize",
        }
        run = tmp_path / "runs" / rid
        put(run / "params.json", p)
        put(run / "summary.json", {"n_trades": 2})
        put(run / "trades.json", [{}, {}])
        for name in ["orders.json", "rejects.json"]:
            put(run / name, [])
        batch["cases"].append(
            {
                "id": f"{num:02d}",
                "status": "done",
                "run_id": rid,
                "params": params,
                "tf": "H1",
                "baseline": num == 1,
                "summary": {"n_trades": 2},
                "request": request,
            }
        )
    put(pack / "batch.json", batch)
    app = SimpleNamespace(segments={"tune": ["2015-01-01", "2021-01-01"]})
    optimizer = SimpleNamespace(app=app, _market_files=lambda req: batch["market_files"])
    server = SimpleNamespace(optimizer=optimizer, screen_jobs=SimpleNamespace(get=lambda *a, **k: None))
    formal = SimpleNamespace(root=tmp_path, server=server, _scope=lambda *a: None, registration_lock=RLock())
    manager = promo.ResearchPromotions(formal)
    monkeypatch.setattr(manager, "wake", lambda: None)
    return manager, batch, ident, d


def test_discovery_and_nomination_do_not_run_or_use_validation(project):
    manager, b, identity, d = project
    req = {"case_id": "02", **identity}
    assert manager.get(CODE, BID)["can_submit"]
    assert not manager.work.exists() and not manager.docs.exists()
    src = (d / "strategy.py").read_bytes()
    result = manager.submit(CODE, BID, req)
    assert result["state"] == "queued" and not result["formal_usable"]
    assert result["target_version"] == 2 and result["params"]["entry_hour"] == 10
    assert manager.submit(CODE, BID, req) == result and manager.get(CODE, BID) == result
    assert (d / "strategy.py").read_bytes() == src and not (d / "篩選記錄.json").exists()
    with pytest.raises(ApiError, match="另一組"):
        manager.submit(CODE, BID, {**identity, "case_id": "01"})
    committed = manager._signed(next(manager.docs.glob("*.json")))
    assert committed["case_id"] == "02" and committed["artifacts"].keys() == {
        "params.json",
        "trades.json",
        "summary.json",
        "orders.json",
        "rejects.json",
    }
    assert manager.claimed_codes() == {CODE}
    with pytest.raises(ApiError):
        manager.submit(CODE, BID, {**req, "code_sha256": "c" * 64})


def test_depleted_case_cannot_be_nominated_after_legacy_recovery(project):
    manager, batch, ident, _ = project
    case = batch["cases"][1]
    path = manager.root / "runs" / case["run_id"] / "trades.json"
    put(path, [{"trade_id": 1, "balance_after": 500, "partial_exits": [
        {"time": "2019-01-09T10:00:00+00:00", "balance_after": 0}]},
               {"trade_id": 2, "balance_after": 12000}])
    original = path.read_bytes()
    view = manager.get(CODE, BID)
    assert view["eligible_case_ids"] == ["01"] and "耗盡" in view["case_block_reasons"]["02"]
    with pytest.raises(ApiError, match="耗盡"):
        manager.submit(CODE, BID, {"case_id": "02", **ident})
    assert path.read_bytes() == original


def test_unrelated_final_receipt_cannot_release_a_frozen_nomination(project):
    manager, batch, identity, _ = project
    nomination = manager.submit(CODE, BID, {"case_id": "02", **identity})
    _, progress = manager._paths(batch)
    progress.parent.mkdir(exist_ok=True, parents=True)
    progress.write_text(json.dumps({"request_sha256": "0" * 64, "state": "approved"}))
    assert manager.claimed_codes() == {CODE}
    with pytest.raises(ApiError, match="進度與已提交收據不符"):
        manager.submit(CODE, BID, {"case_id": "02", **identity})
    progress.write_text(json.dumps({"request_sha256": nomination["request_sha256"], "state": "rejected"}))
    assert not manager.claimed_codes()


@pytest.mark.parametrize(
    "damage",
    [
        "study_basis",
        "partial",
        "tf",
        "date",
        "original",
        "metric",
        "fingerprint",
        "missing_artifact",
        "selected_fixed",
    ],
)
def test_rejects_unverifiable_or_unsupported_case(project, damage):
    manager, b, ident, d = project
    case = b["cases"][1]
    run = manager.root / "runs" / case["run_id"]
    if damage == "study_basis":
        b["basis"] = "screen"
    elif damage == "partial":
        b["cases"][0]["status"] = "running"
    elif damage == "tf":
        case["tf"] = "H4"
    elif damage == "date":
        case["request"]["end"] = b["end"] = "2022-01-01"
    elif damage == "metric":
        case["summary"]["n_trades"] = 99
    elif damage == "fingerprint":
        b["code_sha256"] = "b" * 64
    elif damage == "missing_artifact":
        (run / "trades.json").unlink()
    else:
        raw = json.loads((run / "params.json").read_bytes())
        if damage == "original":
            raw["strategy_freeze"]["version"] = 7
        else:
            case["params"]["hold"] = 2
            raw["strategy_params"]["hold"] = 2
        put(run / "params.json", raw)
    put(manager.root / "runs/_optimization" / BID / "batch.json", b)
    with pytest.raises((ApiError, OSError)):
        manager.submit(CODE, BID, {**ident, "case_id": "02"})
    assert not list(manager.docs.glob("*.json"))


def test_only_successful_rows_can_be_nominated_from_a_finished_partial_research_batch(project):
    manager, batch, identity, _ = project
    rows = batch["cases"]
    failed = rows[0]
    failed.update(status="failed", message="研究工作站傳檔失敗", run_id=None, summary=None)
    for index in range(3, 257):
        hour, stop = divmod(index - 3, 46)
        params = {**failed["params"], "entry_hour": 1 + hour, "stop_pips": 5.0 + stop}
        rows.append(
            {
                **failed,
                "id": f"{index:02d}",
                "baseline": False,
                "params": params,
                "request": {**failed["request"], "params": params},
            }
        )
    put(manager.root / "runs/_optimization" / BID / "batch.json", batch)

    preview = manager.get(CODE, BID)
    assert preview["can_submit"] and preview["eligible_case_ids"] == ["02"]
    assert set(preview["case_block_reasons"]) == {c["id"] for c in rows if c["status"] == "failed"}
    with pytest.raises(ApiError, match="只能提名已完成"):
        manager.submit(CODE, BID, {**identity, "case_id": "256"})
    assert not list(manager.docs.glob("*.json"))
    result = manager.submit(CODE, BID, {**identity, "case_id": "02"})
    assert result["state"] == "queued" and result["case_id"] == "02"
    assert manager.submit(CODE, BID, {**identity, "case_id": "02"}) == result


@pytest.mark.parametrize(
    "damage",
    [
        "running_batch",
        "paused_batch",
        "queued_row",
        "all_failed",
        "missing_run",
        "duplicate_run",
        "invalid_run",
        "invalid_case_id",
    ],
)
def test_partial_research_still_requires_terminal_batch_and_valid_distinct_done_receipts(project, damage):
    manager, batch, identity, _ = project
    first, selected = batch["cases"]
    if damage == "running_batch":
        batch["status"] = "running"
    elif damage == "paused_batch":
        batch["status"] = "paused"
    elif damage == "queued_row":
        first["status"] = "queued"
    elif damage == "all_failed":
        batch["status"] = "failed"
        for case in batch["cases"]:
            case.update(status="failed", run_id=None, summary=None)
    elif damage == "missing_run":
        first["run_id"] = None
    elif damage == "duplicate_run":
        first["run_id"] = selected["run_id"]
    elif damage == "invalid_run":
        first["run_id"] = "../incomplete"
    else:
        first["id"] = "01x"
    put(manager.root / "runs/_optimization" / BID / "batch.json", batch)
    assert manager.get(CODE, BID)["can_submit"] is False
    with pytest.raises(ApiError):
        manager.submit(CODE, BID, {**identity, "case_id": "02"})
    assert not list(manager.docs.glob("*.json"))


def test_restart_detects_modified_research_and_never_changes_frozen_version(project):
    manager, b, ident, d = project
    manager.submit(CODE, BID, {**ident, "case_id": "02"})
    rid = b["cases"][1]["run_id"]
    put(manager.root / "runs" / rid / "orders.json", [{"modified": True}])
    restarted = promo.ResearchPromotions(manager.formal)
    restarted.tick()
    view = restarted.get(CODE, BID)
    assert view["state"] == "blocked" and not view["formal_usable"]
    assert json.loads((d / "凍結.json").read_text())["current"]["version"] == 1


def test_first_batch_mismatch_stays_ineligible_before_freeze_or_validation(project):
    manager, b, identity, d = project
    candidate = {"entry_hour": 10, "stop_pips": 20.0, "hold": 1}
    runner = object.__new__(tune_batch.TuneBatchRunner)
    runner.manifest = {"research_candidate": {"request_sha256": "1" * 64, "params": candidate}}
    runner.entries = {CODE: {"version": 2, "core": {"entry_hour": [8, 10, 12]}}}
    runner.rules = tune_batch.DEFAULT_RULES.copy()
    runner.state = {
        "strategies": {
            CODE: {
                "phase": "grid",
                "preflight": {"defaults": {"entry_hour": 10}},
                "grid": {
                    "state": "done",
                    "cases": [
                        {
                            "params": {"entry_hour": v},
                            "n_trades": 100,
                            "expectancy_pips": score,
                            "status": "done",
                        }
                        for v, score in [(8, 1.0), (10, 3.0), (12, 8.0)]
                    ],
                },
            }
        }
    }
    runner._drive_job = lambda *_: False
    runner._save = lambda: None
    runner._event = lambda *a, **k: None
    assert runner._advance(CODE, None, None)
    stage = runner.state["strategies"][CODE]
    assert stage["phase"] == "candidate_not_selected" and stage["phase"] in tune_batch.TERMINAL
    assert not stage.get("screen") and not stage.get("retune")


def test_complete_native_verdict_and_receipts_required(tmp_path, monkeypatch):
    from fx.data import config
    from fx.operations.batches import BatchOperations
    from fx.screen import batch_state, core, v2
    from fx.shadow.enroll import evaluate
    from screen_util import CFG, SEGS, make_strategy
    from test_screen_v2_core_cohort import _freeze_v2, _v2_snapshot
    from test_screen_v2_entry import _positive_yearly_run_many, _settings

    settings = _settings(tmp_path)
    monkeypatch.setattr(config, "settings", lambda: settings)
    strategies = tmp_path / "strategies"
    log, cohorts, ledger = tmp_path / "usage.tsv", tmp_path / "cohorts", tmp_path / "families.sqlite3"
    monkeypatch.setattr(promo, "locations", lambda _: (log, tmp_path / "holdout.tsv", cohorts, ledger))

    names = ("alpha", "beta", "early_fail", "validation_fail")
    directories = {name: make_strategy(strategies, name) for name in names}
    frozen = {name: _freeze_v2(d, name, "B") for name, d in directories.items()}
    batch = "b" * 64
    monkeypatch.setattr(BatchOperations, "screen_members", lambda _: {name: {"batch": batch} for name in names})

    def compute(specs, **kwargs):
        results = _positive_yearly_run_many(specs, **kwargs)
        for spec, result in zip(specs, results):
            if spec.code == "early_fail" or (spec.code == "validation_fail" and spec.start.startswith("2021-")):
                result["trades"] = []
        return results

    monkeypatch.setattr(v2, "run_many", compute)
    ctx = core.make_ctx(cfg=CFG, segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "cache", workers=1)
    snapshot = _v2_snapshot()

    def verdict(name):
        return promo._approved_record(directories[name], promo._identity(frozen[name]), name, "EURUSD")

    for name, directory in directories.items():
        result = core.screen(
            [directory], ctx=ctx, rules_submission=snapshot, validation_log=log, request_id=name
        )
        assert name in result["records"], result.get("refused")
        assert verdict(name) is None
        assert not evaluate(directory, config.symbols(), None)["ok"]
    published = core.finalize_batch_cohorts(strategies, batch, dict.fromkeys(names, 1))
    assert [published[name]["cohort"]["status"] for name in names] == [
        "candidate",
        "redundant",
        "statistical_fail",
        "statistical_fail",
    ]

    def files_at(paths):
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in paths if p.is_file()}

    def originals():
        return files_at(
            [
                *tmp_path.glob("families.sqlite3*"),
                *cohorts.iterdir(),
                log,
                *(d / core.RECORD_NAME for d in directories.values()),
            ]
        )

    before = originals()
    assert [verdict(name) for name in names] == [True, False, False, False]
    assert originals() == before
    assert [evaluate(directories[name], config.symbols(), None)["ok"] for name in names] == [
        True, False, False, False,
    ]

    owner = "c" * 64
    batch_state.own_cohort(cohorts, "EURUSD", "B", owner)
    batch_state.save_publication(tmp_path / ".cache", owner, {"state": "publishing"})
    assert verdict("alpha") is None and verdict("beta") is None
    batch_state.save_publication(tmp_path / ".cache", owner, {"state": "published"})

    artifact_path = cohorts / "EURUSD-B.json"
    original = artifact_path.read_bytes()
    for damaged in (
        {"members": json.loads(original)["members"]},
        {**json.loads(original), "rules_hash": "d" * 64},
    ):
        put(artifact_path, damaged)
        assert verdict("alpha") is None and verdict("beta") is None
    artifact_path.write_bytes(original)

    record_path = directories["alpha"] / core.RECORD_NAME
    original = record_path.read_bytes()
    record = json.loads(original)
    put(record_path, {**record, "cohort": {**record["cohort"], "cohort_id": "d" * 64}})
    assert verdict("alpha") is None
    record_path.write_bytes(original)

    rows = log.read_text().splitlines(keepends=True)
    used = next(row for row in rows if row.split("\t")[1:2] == ["alpha"])
    log.write_text("".join(rows) + used)
    assert verdict("alpha") is None
    log.write_text("".join(row.replace("2021-01-01", "2020-01-01") if row == used else row for row in rows))
    assert verdict("alpha") is None
    late_end = used.split("\t")
    late_end[8] = "2024-01-01T00:01:00+00:00"
    log.write_text("".join("\t".join(late_end) if row == used else row for row in rows))
    assert verdict("alpha") is None
    log.write_text("".join(rows))
    assert verdict("alpha") is True

    marker = core.validation_pending_path(
        log, "alpha", frozen["alpha"]["sheet_sha256"], frozen["alpha"]["code_sha256"]
    )
    marker.parent.mkdir(exist_ok=True)
    marker.touch()
    assert verdict("alpha") is None
    marker.unlink()

    with closing(sqlite3.connect(ledger)) as db:
        db.execute("PRAGMA wal_autocheckpoint=0")
        sql = "UPDATE first_round_reservations SET request_fingerprint=? WHERE version_id='alpha:v1'"
        db.execute(sql, ("d" * 64,))
        db.commit()
        before = originals()
        assert verdict("alpha") is None
        assert originals() == before
        db.execute(sql, (record["lineage"]["request_fingerprint"],))
        db.commit()
        assert verdict("alpha") is True


def test_concurrent_submits_share_one_committed_nomination(project):
    from concurrent.futures import ThreadPoolExecutor

    m, b, identity, d = project
    request = {"case_id": "02", **identity}
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(lambda _: m.submit(CODE, BID, request), range(4)))
    assert all(answer["request_sha256"] == answers[0]["request_sha256"] for answer in answers)
    assert len(list(m.docs.glob("*.json"))) == 1
    assert (
        len(
            promo.registration._git(
                m.root, "log", "--format=%H", "--", "docs/research-promotions"
            ).stdout.splitlines()
        )
        == 1
    )


def test_market_only_optional_orders_and_missing_required_orders(project):
    manager, b, ident, d = project
    row = b["cases"][1]
    run = manager.root / "runs" / row["run_id"]
    (run / "orders.json").unlink()
    put(run / "summary.json", {"n_trades": 2, "n_orders": 1})
    with pytest.raises(ApiError, match="掛單收據遺失"):
        manager.submit(CODE, BID, {"case_id": "02", **ident})
    put(run / "summary.json", {"n_trades": 2})
    manager.submit(CODE, BID, {"case_id": "02", **ident})
    assert manager._signed(next(manager.docs.glob("*.json")))["artifacts"]["orders.json"] is None
    put(run / "orders.json", [])
    manager.tick()
    assert manager.get(CODE, BID)["state"] == "blocked"


@pytest.mark.parametrize("case_id", ["01", "02"])
def test_crlf_candidate_uses_exact_native_source_bytes(project, case_id):
    manager, b, ident, d = project
    pack = manager.root / "runs/_optimization" / BID
    source = (d / "strategy.py").read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    new_hash = promo._hash(source)
    for directory in (d, pack / "strategies" / CODE):
        (directory / "strategy.py").write_bytes(source)
        for name in ("凍結.json", "校驗記錄.json"):
            path = directory / name
            obj = json.loads(path.read_bytes())
            if name == "凍結.json":
                obj["current"]["code_sha256"] = new_hash
            else:
                obj["code_sha256"] = new_hash
            put(path, obj)
    ident["code_sha256"] = b["code_sha256"] = new_hash
    put(pack / "batch.json", b)
    for case in b["cases"]:
        p = manager.root / "runs" / case["run_id"] / "params.json"
        obj = json.loads(p.read_bytes())
        obj["strategy_freeze"] = ident
        put(p, obj)
    promo.registration._git(manager.root, "add", "--", "strategies")
    promo.registration._git(manager.root, "commit", "-qm", "Freeze CRLF source", "--", "strategies")
    manager.submit(CODE, BID, {"case_id": case_id, **ident})
    doc = manager._signed(next(manager.docs.glob("*.json")))
    expected = (
        promo.retune.prepare_retune_source(source.decode(), promo.parse(d / promo.SHEET_NAME), doc["changes"])[
            1
        ].encode()
        if doc["changes"]
        else source
    )
    assert b"\r\n" in expected and doc["expected_code_sha256"] == promo._hash(expected)


def test_pending_original_finishes_before_new_version_nomination(project, monkeypatch):
    from test_tune_batch import DEFAULTS, FakeClient, losing

    manager, b, ident, d = project
    defaults = b["cases"][0]["params"]
    monkeypatch.setitem(DEFAULTS, CODE, defaults)
    original = promo.registration.register(manager.root, d, ident)
    client = FakeClient({CODE: losing}, polls=0)
    manager.formal.client = client
    runner = tune_batch.TuneBatchRunner(
        original,
        repo_root=manager.root,
        client=client,
        tune_range=("2015-01-01", "2021-01-01"),
        progress=lambda msg: None,
    )
    ready = manager.get(CODE, BID)
    assert not ready["can_submit"] and "原流程" in ready["message"]
    with pytest.raises(ApiError, match="原流程"):
        manager.submit(CODE, BID, {"case_id": "02", **ident})
    assert manager.claimed_codes() == set()
    for _ in range(4):
        runner.tick(choose_worker=lambda *args: "local")
    assert runner.state["strategies"][CODE]["phase"] == "first_batch_fail"
    assert promo.tune_gate.untuned_b_reason(d, 1) == promo.tune_gate.EXCLUDED_REASON
    evidence = (
        runner.state_path.read_bytes(),
        original.read_bytes(),
        (runner.state_dir / "events.jsonl").read_bytes(),
    )
    ready = manager.get(CODE, BID)
    assert ready["eligible_case_ids"] == ["02"] and "原判" in ready["case_block_reasons"]["01"]
    result = manager.submit(CODE, BID, {"case_id": "02", **ident})
    assert result["state"] == "queued" and result["target_version"] == 2
    assert evidence == (
        runner.state_path.read_bytes(),
        original.read_bytes(),
        (runner.state_dir / "events.jsonl").read_bytes(),
    )
    assert len(client.submits) == 1 and len(client.screens) == 0 and not (d / "篩選記錄.json").exists()


def test_active_member_handoff_and_pending_published_result(project, monkeypatch):
    from test_formal_tuning_dispatch import formal as formal_module
    from screen_util import mark_tuned
    from fx.screen import core

    manager, b, ident, d = project
    path = mark_tuned(d)
    (manager.root / "docs/auto-tune").mkdir()
    # The original (now eligible) centre is also the manually nominated research row.
    manager.submit(CODE, BID, {"case_id": "01", **ident})
    assert manager.claimed_codes() == {CODE}
    standin = SimpleNamespace(promotions=manager, root=manager.root)
    native = formal_module.FormalTuning.native_candidates
    assert native(standin, [d]) == [d]
    (path.parent / "pause.json").write_text("{}")
    assert native(standin, [d]) == []
    (path.parent / "pause.json").unlink()
    checkpoint = json.loads(path.read_bytes())
    stage = checkpoint["strategies"][CODE]
    job_id = "f" * 12
    stage["phase"] = "done"
    stage["screen"].update(state="submitted", job_state="done", job_id=job_id)
    put(path, checkpoint)
    assert promo.tune_gate.untuned_b_reason(d, 1) is None
    doc = manager._signed(next(manager.docs.glob("*.json")))
    manager.server.screen_jobs.get = lambda *args, **kw: {"code": CODE, "id": job_id, **ident, "state": "done"}
    monkeypatch.setattr(core, "read_record", lambda *_: {**ident, "cohort": {"status": "pending_cohort"}})
    monkeypatch.setattr(promo, "_approved_record", lambda *_: None)
    fake = SimpleNamespace(state=checkpoint, tick=lambda **kw: None)
    progress = manager.work / (CODE + "-v1.json")
    state = {"target": ident, "request_sha256": doc["request_sha256"]}
    manager._drive(doc, state, progress, fake)
    assert state["state"] == "screening" and state["screen_job_id"] == job_id
    # Publication can have written the candidate pointer before its lock/owner is released.
    monkeypatch.setattr(core, "read_record", lambda *_: {**ident, "cohort": {"status": "candidate"}})
    manager._drive(doc, state, progress, fake)
    assert state["state"] == "screening" and not manager.get(CODE, BID)["formal_usable"]
    monkeypatch.setattr(promo, "_approved_record", lambda *_: True)
    manager._drive(doc, state, progress, fake)
    assert state["state"] == "approved" and manager.get(CODE, BID)["formal_usable"]


def test_resume_same_explicit_request_before_git_commit(project, monkeypatch):
    manager, b, ident, d = project
    commit = promo.registration._commit

    def crash(root, path, content):
        path.write_bytes(content)
        raise ConnectionError("lost between write and commit")

    monkeypatch.setattr(promo.registration, "_commit", crash)
    with pytest.raises(ConnectionError):
        manager.submit(CODE, BID, {"case_id": "02", **ident})
    initial = next(manager.docs.glob("*.json")).read_bytes()
    assert not manager.claimed_codes()
    monkeypatch.setattr(promo.registration, "_commit", commit)
    reopened = manager.get(CODE, BID)
    assert reopened["state"] == "none" and reopened["eligible_case_ids"] == ["02"]
    assert "原提名" in reopened["case_block_reasons"]["01"]
    with pytest.raises(ApiError, match="不符"):
        manager.submit(CODE, BID, {"case_id": "01", **ident})
    result = manager.submit(CODE, BID, {"case_id": "02", **ident})
    assert result["state"] == "queued" and manager.claimed_codes() == {CODE}
    assert next(manager.docs.glob("*.json")).read_bytes() == initial


@pytest.mark.parametrize(("commit_stage", "interrupted_version"), [("reason", 1), ("frozen", 2)])
def test_busy_git_index_retries_the_same_native_upgrade(tmp_path, monkeypatch, commit_stage, interrupted_version):
    from functools import partial
    from fx.data import config
    from fx.genflow import state as gen
    from fx.stratgen import freeze, lint
    from stratgen_util import copy_demo
    from test_stratgen_retune import git, synth_verify

    cfg = config.settings()
    for rel in (*freeze.DEP_FILES, freeze.SIMULATION_FILE):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(config.ROOT / rel, tmp_path / rel)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    cfg.update(runs_dir="runs", validation_log="validation.tsv", holdout_log="holdout.tsv")
    cfg["screen_v2"].update(family_ledger="family.sqlite3", cohort_dir="cohorts")
    monkeypatch.setattr(config, "settings", lambda: cfg)
    directory = copy_demo(tmp_path / "strategies", CODE)
    idea = directory / gen.SOURCE_DIR / gen.ORIGINAL_NAME
    idea.parent.mkdir(exist_ok=True)
    idea.write_text("Original synthetic strategy idea")
    assert synth_verify(directory, None, None, lint.lint(directory))["passed"]
    source = freeze.freeze(directory)
    commit_strategies(tmp_path)
    changes = {"fast": 12}
    _, updated = promo.retune.prepare_retune_source(
        (directory / promo.CODE_NAME).read_text(), promo.parse(directory / promo.SHEET_NAME), changes,
    )
    nomination = {
        "code": CODE, "source": promo._identity(source), "family_id": CODE, "symbol": "EURUSD",
        "changes": changes, "target_version": 2, "expected_code_sha256": promo._hash(updated.encode()),
        "source_commit": git(tmp_path, "rev-parse", "HEAD").strip(), "created": tune_batch._now(),
        "rationale": "人工提名測試", "request_sha256": "a" * 64,
    }
    server = SimpleNamespace(screen_jobs=SimpleNamespace(get=lambda *a, **kw: None))
    formal = SimpleNamespace(root=tmp_path, server=server, _scope=lambda *a: None)
    manager = promo.ResearchPromotions(formal)
    status = manager.work / f"{CODE}-v1.json"
    state = manager._status(nomination, status)
    monkeypatch.setattr(promo.retune, "retune", partial(promo.retune.retune, verify_fn=synth_verify))
    writer, method = ((promo.retune, "commit_reason_file") if commit_stage == "reason"
                      else (tune_batch, "commit_retuned"))
    original = getattr(writer, method)

    def busy(*args, **kwargs):
        lock = tmp_path / ".git/index.lock"
        lock.touch()
        try:
            return original(*args, **kwargs)
        finally:
            lock.unlink()

    with monkeypatch.context() as interrupted:
        interrupted.setattr(writer, method, busy)
        with pytest.raises(promo.RETRY):
            manager._freeze_candidate(directory, nomination, state, status)
    assert freeze.freeze_status(directory)["version"] == interrupted_version
    restarted = promo.ResearchPromotions(formal)
    restarted._freeze_candidate(directory, nomination, restarted._status(nomination, status), status)
    assert freeze.freeze_status(directory)["code_sha256"] == nomination["expected_code_sha256"]
    assert freeze.freeze_status(directory)["version"] == 2
    assert promo.LineageLedger(tmp_path / "family.sqlite3").get_family("EURUSD", CODE)["upgrades"] == 1
    assert git(tmp_path, "diff", "HEAD", "--name-only", "--", *(str(directory / n) for n in promo.retune.BACKUP_FILES)) == ""


def test_legacy_shared_plan_handoff_drives_only_the_nominated_code(project, monkeypatch):
    from screen_util import mark_tuned
    from fx.screen.v2_rules import canonical_hash

    manager, b, ident, d = project
    add_frozen(d.parent, "untouched")
    commit_strategies(manager.root)
    old_state = mark_tuned(d, legacy=True)
    state = json.loads(old_state.read_bytes())
    manifest = manager.root / state["manifest_path"]
    data = json.loads(manifest.read_bytes())
    data["strategies"].append(dict(data["strategies"][0], code="untouched"))
    data.pop("manifest_sha256")
    digest = canonical_hash(data)
    data["manifest_sha256"] = digest
    put(manifest, data)
    promo.registration._git(
        manager.root, "commit", "--only", "-qm", "Shared historical plan", "--", state["manifest_path"]
    )
    state["manifest_sha256"] = digest
    state["strategies"][CODE]["grid"]["client_ref"] = f"tb-{digest[:12]}-{CODE}-grid"
    state["strategies"]["untouched"] = {"phase": "pending"}
    old_state.unlink()
    checkpoint = old_state.parent.parent / digest[:12] / "state.json"
    put(checkpoint, state)
    assert promo.tune_gate.untuned_b_reason(d, 1) is None
    manager.formal.client = SimpleNamespace()
    manager.submit(CODE, BID, {"case_id": "01", **ident})
    observed = []

    def handoff(doc, status, path, runner):
        observed.append(list(runner.entries))
        assert runner.state["strategies"]["untouched"] == {"phase": "pending"}

    monkeypatch.setattr(manager, "_drive", handoff)
    manager.tick()
    assert observed == [[CODE]]
    assert json.loads(checkpoint.read_bytes())["strategies"]["untouched"] == {"phase": "pending"}


def test_readiness_reuses_baseline_but_respects_max_family_upgrades(project, monkeypatch):
    from fx.screen.v2_lineage import LineageLedger

    manager, b, ident, d = project
    ledgerpath = manager.root / "family.sqlite3"
    ledger = LineageLedger(ledgerpath)
    evidence = {
        "references": [{"uri": "synthetic:formal-flow", "sha256": "f" * 64}],
        "tunable_parameters": True,
    }
    ledger.register_family(
        "EURUSD",
        CODE,
        "B",
        evidence,
        strategy_code=CODE,
        version_id=CODE + ":v1",
        freeze_fingerprints={k: ident[k] for k in tune_batch.HASH_FIELDS},
    )
    with closing(ledger._connect()) as db:
        db.execute("UPDATE families SET upgrades=2")
        db.commit()
    old_locations = promo.locations(manager.root)
    monkeypatch.setattr(promo, "locations", lambda root: (*old_locations[:3], ledgerpath))
    before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in manager.root.glob("family.sqlite3*")}
    result = manager.get(CODE, BID)
    assert result["eligible_case_ids"] == ["01"] and "兩次" in result["case_block_reasons"]["02"]
    assert before == {
        p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in manager.root.glob("family.sqlite3*")
    }
    with pytest.raises(ApiError, match="兩次"):
        manager.submit(CODE, BID, {**ident, "case_id": "02"})


@pytest.mark.parametrize("condition", ["sibling_holdout", "holdout_after_submit", "different_fingerprints"])
def test_submission_and_restart_check_the_same_family_evidence_as_preview(project, condition):
    manager, _, identity, directory = project
    _, holdout, _, db_path = promo.locations(manager.root)
    ledger = promo.LineageLedger(db_path)
    fingerprints = {k: identity[k] for k in tune_batch.HASH_FIELDS}
    evidence = promo.read_freeze(directory)["current"]["screen_v2"]["source_evidence"]
    if condition == "different_fingerprints":
        fingerprints["code_sha256"] = "0" * 64
    ledger.register_family(
        "EURUSD", CODE, "B", evidence, strategy_code=CODE, version_id=f"{CODE}:v1",
        freeze_fingerprints=fingerprints,
    )
    request = {**identity, "case_id": "02"}
    if condition != "different_fingerprints":
        ledger.declare_upgrade("EURUSD", CODE, "sibling:v1", "cross-code upgrade", "variant", evidence)
        ledger.bind_upgrade("EURUSD", CODE, "sibling:v1", "sibling", fingerprints, evidence)
        assert manager.get(CODE, BID)["can_submit"]
        if condition == "holdout_after_submit":
            assert manager.submit(CODE, BID, request)["state"] == "queued"
        holdout.write_text("2026-01-01\tsibling\tEURUSD\tH1\t2024-01-01\t2026-01-01\n")
    if condition == "holdout_after_submit":
        restarted = promo.ResearchPromotions(manager.formal)
        restarted.tick()
        assert restarted.get(CODE, BID)["state"] == "blocked"
        assert promo.freeze_status(directory)["version"] == identity["version"]
    else:
        assert not manager.get(CODE, BID)["can_submit"]
        with pytest.raises(ApiError, match="保留段|指紋"):
            manager.submit(CODE, BID, request)
        assert not list(manager.docs.glob("*.json"))


def test_corrupt_nomination_does_not_interrupt_other_work_or_commit_an_unsigned_claim(project):
    manager, b, ident, d = project
    manager.submit(CODE, BID, {"case_id": "02", **ident})
    (manager.docs / "a-v1.json").write_text("{")
    corrupt = manager.docs / "broken-v1.json"
    corrupt.write_text("null")
    promo.registration._git(manager.root, "add", "--", str(corrupt))
    promo.registration._git(manager.root, "commit", "-qm", "Malformed fixture", "--", str(corrupt))
    (manager.root / "runs" / b["cases"][1]["run_id"] / "trades.json").unlink()
    manager.tick()
    assert manager.get(CODE, BID)["state"] == "blocked"
    assert "a" not in manager.claimed_codes()


def test_missing_working_copy_cannot_replace_a_committed_nomination(project):
    manager, _, identity, _ = project
    manager.submit(CODE, BID, {"case_id": "01", **identity})
    receipt, = manager.docs.glob("*.json")
    previous = receipt.read_bytes()
    promo.registration._git(manager.root, "rm", "--", str(receipt))
    with pytest.raises(ApiError, match="Git"):
        manager.submit(CODE, BID, {"case_id": "02", **identity})
    assert tune_batch._git_head_blob(manager.root, receipt.relative_to(manager.root).as_posix()) == previous


def test_readiness_explains_a_fixed_or_constrained_value_before_submit(project, monkeypatch):
    manager, batch, identity, directory = project
    row = batch["cases"][1]
    row["params"]["hold"] = 2
    batch_path = manager.root / "runs/_optimization" / BID / "batch.json"
    put(batch_path, batch)
    view = manager.get(CODE, BID)
    assert view["eligible_case_ids"] == ["01"] and "固定" in view["case_block_reasons"]["02"]
    row["params"]["hold"] = 1
    put(batch_path, batch)
    build_entry = promo.registration.build_entry

    def constrained(source):
        return {**build_entry(source), "constraints": ["entry_hour < 10"]}

    monkeypatch.setattr(promo.registration, "build_entry", constrained)
    view = manager.get(CODE, BID)
    assert view["eligible_case_ids"] == ["01"] and "約束" in view["case_block_reasons"]["02"]
    with pytest.raises(ApiError, match="約束"):
        manager.submit(CODE, BID, {**identity, "case_id": "02"})
    assert not list(manager.docs.glob("*.json"))
