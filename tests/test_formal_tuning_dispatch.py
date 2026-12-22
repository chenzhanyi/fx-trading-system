"""Regressions at the boundaries of automatic tuning, formal screening and the dashboard."""
import json
import os
from threading import Event
from types import SimpleNamespace

import pytest
import yaml

from fx.operations.batches import BatchOperations
from fx.stratgen.freeze import freeze_status
from fx.screen import v2_rules
from fx.web import formal_tuning as formal
from fx.web.optimize_manager import MARKET_CHANGED
from screen_util import freeze_now, make_strategy
from test_screen_api_jobs import _request, idle_queue, screen_site  # noqa: F401 (pytest fixtures)
from test_tune_batch import DEFAULTS, FakeClient, git, seal


def add_frozen(root, code, *, only_switch=False, ambiguous=False):
    directory = make_strategy(root, code)
    sheet = directory / '規則單.md'
    text = sheet.read_text()
    if only_switch:
        text = text.replace('1–22', '固定').replace('5.0–50.0', '固定')
    if ambiguous:
        text += '\n## 參數約束\n\n- entry_hour 與 stop_pips 之間的限制由操作者決定。\n'
    sheet.write_text(text)
    freeze_now(directory)
    f = directory / '凍結.json'
    doc = json.loads(f.read_text())
    evidence = {'references': [{'uri': 'synthetic:formal-flow', 'sha256': 'f' * 64}]}
    doc['current']['screen_v2'] = {'classification': 'B', 'family_id': code,
                                  'family_source_evidence': evidence,
                                  'source_evidence': {**evidence, 'tunable_parameters': True}}
    f.write_text(json.dumps(doc, ensure_ascii=False))
    (directory / '校驗記錄.json').write_text(json.dumps({
        'passed': True, **{k: doc['current'][k] for k in formal.FINGERPRINT}}))
    return directory


def commit_strategies(root):
    git(root, 'init', '-q')
    git(root, 'config', 'user.name', 'Test')
    git(root, 'config', 'user.email', 'test@example.invalid')
    git(root, 'add', '--', 'strategies')
    git(root, 'commit', '-qm', 'Frozen fixtures')


def enable_two_rounds():
    rules = yaml.safe_load(v2_rules.DEFAULT_CONFIG.read_text())
    rules['enabled'] = True
    v2_rules.DEFAULT_CONFIG.write_text(yaml.safe_dump(rules, allow_unicode=True))


def test_grid_progress_only_links_matching_original_batch():
    frozen = dict(version=1, sheet_sha256="a"*64, code_sha256="b"*64)
    grid = dict(batch_id="d"*12, client_ref="tb-111111111111-alpha-grid")
    batch = dict(**frozen, id=grid["batch_id"], client_ref=grid["client_ref"], strategy="alpha", basis="screen",
                 status="paused", can_retry_memory=True)
    assert formal._grid_progress(batch, "alpha", frozen, grid) == {
        "id": batch["id"], "client_ref": grid["client_ref"], "status": "paused", "memory": True,
        "can_retry_memory": True, "can_retry_failed": False}
    batch["retry_blocked_reason"] = MARKET_CHANGED
    assert formal._grid_progress(batch, "alpha", frozen, grid) == {
        "id": batch["id"], "client_ref": grid["client_ref"], "status": "paused", "memory": False,
        "can_retry_memory": False, "can_retry_failed": False, "retry_blocked_reason": MARKET_CHANGED}
    for change in (dict(version=2), dict(version=True), dict(code_sha256="c"*64), dict(sheet_sha256="c"*64), dict(id="e"*12),
                   dict(basis="usd"), dict(strategy="beta"), dict(client_ref="tb-222222222222-alpha-grid")):
        assert formal._grid_progress({**batch, **change}, "alpha", frozen, grid) is None


def test_original_retry_endpoint_observes_registered_scope_and_reuses_the_grid(screen_site, monkeypatch):
    server, screen_started, _ = screen_site
    directory = add_frozen(server.app.strategies_dir, "recoverable")
    commit_strategies(directory.parent.parent)
    enable_two_rounds()
    server.screen_jobs.set_auto_enabled(True)
    station = "windows-mt4"
    monkeypatch.setattr(server.optimizer, "_ensure_thread", lambda: None)
    monkeypatch.setattr("fx.web.optimize_manager.load_hosts", lambda _: {station: SimpleNamespace(enabled=True)})
    monkeypatch.setattr(server.compute_pool, "can_start", lambda worker, *_a, **_k: worker == station)
    market = server.app.data_dir / "m1/EURUSD/2015.parquet"
    market.parent.mkdir(parents=True)
    market.write_bytes(b"registered market")
    server.formal_tuning.scan([directory], [{"id": station, "state": "ready"}], {})
    original, = server.optimizer._batches()
    batch = json.loads(json.dumps(original))
    batch["status"] = "done"
    for case in batch["cases"]:
        case.update(status="done", run_id=f"original_opt-{batch['id']}-{case['id']}",
                    summary={"n_trades": 3}, pips={"n_trades": 3})
    missing = batch["cases"][-1]
    missing.update(status="failed", error_kind="upload_not_started", run_id=None, summary=None, pips=None,
                   message="遠端SCP傳檔逾時")
    server.optimizer._write(batch)
    view = f"/api/optimize/{directory.name}/{batch['id']}"
    retry = view + "/retry-failed"
    ref = {"client_ref": batch["client_ref"]}
    assert _request(server, "GET", view)[1]["can_retry_failed"]
    members = {directory.name: {"cancelled": True}}
    monkeypatch.setattr(BatchOperations, "screen_members", lambda _: members)
    assert "取消" in _request(server, "GET", view)[1]["retry_blocked_reason"]
    assert _request(server, "POST", retry, ref, "screen-token")[0] == 409
    members.clear()
    status, recovered = _request(server, "POST", retry, ref, "screen-token")
    assert status == 202 and recovered["id"] == batch["id"] and recovered["case_retries"] == 1
    assert _request(server, "POST", retry, ref, "screen-token")[0] == 409
    stored, = server.optimizer._batches()
    assert stored["cases"][:-1] == batch["cases"][:-1] and stored["cases"][-1]["status"] == "queued"
    assert not screen_started.is_set()


def test_registration_waits_for_worker_and_review_is_bound_to_frozen_identity(screen_site, monkeypatch):
    server, _, _ = screen_site
    directory = server.app.strategies_dir
    normal = add_frozen(directory, 'ordinary')
    review = add_frozen(directory, 'ambiguous', ambiguous=True)
    fixed = add_frozen(directory, 'fixed_only', only_switch=True)
    commit_strategies(directory.parent)
    enable_two_rounds()
    server.screen_jobs.set_auto_enabled(True)
    monkeypatch.setattr(server.compute_pool, 'can_start', lambda *a, **k: False)
    server.formal_tuning.scan([normal, review, fixed], [], {})
    def view(code):
        status, result = _request(server, 'GET', f'/api/screen/{code}/tuning')
        assert status == 200
        return result
    ordinary = view('ordinary')
    assert ordinary['label'] == '等待調優空位', ordinary
    assert view('ordinary')['plan']['core'] and not view('ordinary')['reviewable']
    assert not list(server.optimizer._batches())
    # 2026-12-08 裁定：無可調數值參數不滯留在複審，登記空網格，以凍結預設值回測一次。
    fixed_view = view('fixed_only')
    assert fixed_view['state'] == 'grid' and fixed_view['label'] == '等待調優空位' and not fixed_view['reviewable']
    assert fixed_view['plan']['core'] == {} and fixed_view['plan']['non_core_scan'] == {}
    assert '無可調參數' in fixed_view['message']
    detail = view('ambiguous')
    assert detail['state'] == 'review' and detail['reviewable']
    assert 'stop_pips' in {p['name'] for p in detail['parameters'] if p['adjustable']}
    body = {k: detail[k] for k in formal.IDENTITY}
    body.update(core={'entry_hour': [7, 8, 9]}, non_core_scan={'stop_pips': [20., 30.]},
                constraints=['entry_hour < stop_pips'])
    path = '/api/screen/ambiguous/tuning'
    assert _request(server, 'POST', path, body)[0] == 403
    assert _request(server, 'POST', path, dict(body, version=2), 'screen-token')[0] == 409
    assert _request(server, 'POST', path, dict(body, constraints=[]), 'screen-token')[0] == 400
    status, received = _request(server, 'POST', path, body, 'screen-token')
    assert status == 200 and received['plan']['core'] == body['core']
    assert not received['reviewable'] and _request(server, 'POST', path, body, 'screen-token')[0] == 409
    server.formal_tuning.scan([normal, review, fixed], [], {})
    assert len(list((directory.parent/'docs/auto-tune').glob('*.json'))) == 3
    assert not list(server.optimizer._batches())


def test_active_batch_adopts_ordinary_b_tuning_at_the_idle_dispatcher(idle_queue, monkeypatch):
    manager, hosts = idle_queue
    d = add_frozen(manager.strategies_dir, "batch_member")
    member = {"batch": "b" * 64, "plan": "p1", "key": "idea", "family": d.name,
              "fingerprint": "a" * 64, "ready": True}
    (d / "流程狀態.json").write_text(json.dumps({"origin": {
        "key": member["key"], "plan": member["plan"], "family_id": member["family"],
        "fingerprint": member["fingerprint"]}}))
    members = {d.name: member}
    monkeypatch.setattr(BatchOperations, "screen_members", lambda root: members)
    commit_strategies(d.parent.parent)
    enable_two_rounds()
    monkeypatch.setitem(DEFAULTS, d.name, {"entry_hour": 8, "stop_pips": 20.0, "hold": 1})
    scores = FakeClient({d.name: lambda params: (1.0, 30)}, polls=0)
    server = SimpleNamespace(app=SimpleNamespace(strategies_dir=d.parent), screen_jobs=manager,
                             optimizer=SimpleNamespace(occupied_workers=set, submit=scores.optimize_submit,
                                                       get=scores.optimize_get, describe=scores.optimize_describe),
                             gen=None, compute_pool=SimpleNamespace(can_start=lambda *args, **kw: True),
                             _workstation_stop=Event(), _admission_closed=False)
    dispatcher = formal.FormalTuning(server)
    member["ready"] = False
    dispatcher.scan([d], hosts, members)
    assert dispatcher.detail(d.name)["state"] == "held" and not scores.submits
    member["ready"] = True
    assert dispatcher.detail(d.name)["state"] == "waiting"
    dispatcher.scan([d], hosts, members)
    assert len(scores.submits) == 1
    assert dispatcher.detail(d.name)["state"] == "screen" and manager.listing()["jobs"] == []
    assert dispatcher.native_candidates([d], {}) == []
    for field in ("paused", "cancelled"):
        member[field] = True
        assert dispatcher.native_candidates([d], members) == []
        dispatcher.scan([d], hosts, members)
        assert manager.listing()["jobs"] == []
        del member[field]
    checkpoint, = (d.parent.parent / ".cache/tune-batch").glob("*/state.json")
    pause = checkpoint.parent / "pause.json"
    pause.write_text("{}")
    assert dispatcher.native_candidates([d], members) == []
    pause.unlink()
    jobs = manager.submit_available(dispatcher.native_candidates([d], members), hosts, batch_members=members)
    assert len(jobs) == 1 and jobs[0]["batch_sha256"] == member["batch"]
    dispatcher.scan([d], hosts, members)
    assert dispatcher.detail(d.name)["state"] == "done"
    assert manager.submit_available(dispatcher.native_candidates([d], members), hosts, batch_members=members) == []
    assert len(scores.submits) == 1 and len(manager.listing()["jobs"]) == 1


@pytest.mark.parametrize("profitable", [True, False])
def test_fixed_parameter_strategy_runs_the_frozen_defaults_once_then_screens(idle_queue, monkeypatch, profitable):
    """無可調數值參數：自動登記空網格→只回測凍結預設值一次→基準賺錢則送篩，否則第一批不合格。"""
    manager, hosts = idle_queue
    d = add_frozen(manager.strategies_dir, "fixed_member", only_switch=True)
    member = {"batch": "b" * 64, "plan": "p1", "key": "idea", "family": d.name,
              "fingerprint": "a" * 64, "ready": True}
    (d / "流程狀態.json").write_text(json.dumps({"origin": {
        "key": member["key"], "plan": member["plan"], "family_id": member["family"],
        "fingerprint": member["fingerprint"]}}))
    members = {d.name: member}
    monkeypatch.setattr(BatchOperations, "screen_members", lambda root: members)
    commit_strategies(d.parent.parent)
    enable_two_rounds()
    monkeypatch.setitem(DEFAULTS, d.name, {"entry_hour": 8, "stop_pips": 20.0, "hold": 1})
    scores = FakeClient({d.name: lambda params: (1.0, 30) if profitable else (-1.0, 30)}, polls=0)
    server = SimpleNamespace(app=SimpleNamespace(strategies_dir=d.parent), screen_jobs=manager,
                             optimizer=SimpleNamespace(occupied_workers=set, submit=scores.optimize_submit,
                                                       get=scores.optimize_get, describe=scores.optimize_describe),
                             gen=None, compute_pool=SimpleNamespace(can_start=lambda *args, **kw: True),
                             _workstation_stop=Event(), _admission_closed=False)
    dispatcher = formal.FormalTuning(server)
    dispatcher.scan([d], hosts, members)
    assert [body["values"] for _, body in scores.submits] == [{}]
    detail = dispatcher.detail(d.name)
    assert detail["plan"]["core"] == {} and "無可調參數" in detail["message"]
    if profitable:
        assert detail["state"] == "screen" and detail["selected_params"] == {}
        assert manager.listing()["jobs"] == []
    else:
        assert detail["state"] == "first_batch_fail"
    dispatcher.scan([d], hosts, members)
    assert len(scores.submits) == 1


def test_detail_distinguishes_failed_candidates_and_shows_scan_progress(screen_site, monkeypatch):
    server, _, _ = screen_site
    directory = add_frozen(server.app.strategies_dir, 'progress')
    commit_strategies(directory.parent.parent)
    enable_two_rounds()
    server.screen_jobs.set_auto_enabled(True)
    monkeypatch.setattr(server.compute_pool, 'can_start', lambda *a, **k: False)
    server.formal_tuning.scan([directory], [], {})
    checkpoint, = (directory.parent.parent/'.cache/tune-batch').glob('*/state.json')
    state = json.loads(checkpoint.read_text())
    stage = state['strategies'][directory.name]
    stage['grid'].update(batch_id='a' * 12, state='submitted', worker='windows-office')
    checkpoint.write_text(json.dumps(state))
    monkeypatch.setattr(server.optimizer, 'peek', lambda *args: {
        'completed': 3, 'failed': 2, 'total': 4, 'worker': 'windows-office'})
    view = lambda: _request(server, 'GET', '/api/screen/progress/tuning')[1]
    assert '已有成績 1／4 組，執行失敗 2 組' in view()['message']
    stage.update(phase='scan', scans={'entry_hour': {'state': 'done'}, 'stop_pips': {'state': 'submitted'}})
    checkpoint.write_text(json.dumps(state))
    assert '已完成 1／2 項。 正在掃描 stop_pips' in view()['message']


def test_catalog_and_detail_publish_only_the_current_grids_retry_block(screen_site, monkeypatch):
    server, _, _ = screen_site
    directory = add_frozen(server.app.strategies_dir, "alpha")
    commit_strategies(directory.parent.parent)
    enable_two_rounds()
    server.screen_jobs.set_auto_enabled(True)
    monkeypatch.setattr(server.compute_pool, "can_start", lambda *a, **k: False)
    server.formal_tuning.scan([directory], [], {})
    checkpoint, = (directory.parent.parent / ".cache/tune-batch").glob("*/state.json")
    state = json.loads(checkpoint.read_text())
    stage = state["strategies"]["alpha"]
    grid = stage["grid"]
    grid.update(batch_id="a" * 12, state="submitted")
    frozen = freeze_status(directory)
    batch = {**{k: frozen[k] for k in formal.IDENTITY}, "id": grid["batch_id"], "client_ref": grid["client_ref"],
             "strategy": "alpha", "basis": "screen", "completed": 1, "failed": 1, "total": 2,
             "retry_blocked_reason": MARKET_CHANGED}
    reads = []

    def peek(code, batch_id):
        assert (code, batch_id) == ("alpha", grid["batch_id"])
        reads.append(batch_id)
        return batch

    monkeypatch.setattr(server.optimizer, "peek", peek)
    monkeypatch.setattr(server.optimizer, "get", lambda *a: pytest.fail("a formal view entered the optimizer dispatcher"))

    def catalog():
        status, listing = _request(server, "GET", "/api/screen")
        assert status == 200
        return next(row["formal_tuning"] for row in listing["strategies"] if row["code"] == "alpha")

    for phase, status in (("grid", "paused"), ("error", "failed")):
        batch["status"] = status
        stage["phase"] = phase
        if phase == "error":
            stage.update(resume={"job": "grid", "phase": "grid"}, error="上次工作站傳檔失敗")
            grid.update(state="failed", cases=[{"status": "failed"}])
        checkpoint.write_text(json.dumps(state))
        row = catalog()
        if phase == "grid":
            assert row["grid_id"] == grid["batch_id"]
        assert row["grid_progress"]["status"] == status
        assert row["grid_progress"]["retry_blocked_reason"] == row["message"] == MARKET_CHANGED
        status_code, detail = _request(server, "GET", "/api/screen/alpha/tuning")
        assert status_code == 200
        assert detail["grid_progress"] == row["grid_progress"] and detail["message"] == MARKET_CHANGED

    # Old terminal checkpoints from before CaseFailure still have an original grid but no resume marker.
    stage.pop("resume")
    checkpoint.write_text(json.dumps(state))
    before = checkpoint.read_bytes()
    assert catalog()["grid_progress"]["retry_blocked_reason"] == MARKET_CHANGED
    assert checkpoint.read_bytes() == before
    batch["code_sha256"] = "f" * 64
    row = catalog()
    assert "grid_progress" not in row and MARKET_CHANGED not in row["message"]
    assert len(reads) == 6
    for phase in ("error", "scan"):
        stage.update(phase=phase, resume={"job": "scan-stop_pips"})
        checkpoint.write_text(json.dumps(state))
        assert "grid_progress" not in catalog()
    assert len(reads) == 6


def test_paused_existing_record_and_stale_receipts_never_get_new_grids(screen_site, monkeypatch):
    server, _, _ = screen_site
    directory = server.app.strategies_dir
    held = add_frozen(directory, 'held')
    previous = add_frozen(directory, 'already_screened')
    used = add_frozen(directory, 'validation_used')
    unverified = add_frozen(directory, 'unverified')
    (unverified/'校驗記錄.json').unlink()
    frozen = freeze_status(previous)
    (previous/'篩選記錄.json').write_text(json.dumps({k: frozen[k] for k in formal.IDENTITY}))
    commit_strategies(directory.parent)
    enable_two_rounds()
    server.screen_jobs.set_auto_enabled(True)
    members = {'held': {'ready': False}}
    monkeypatch.setattr(BatchOperations, 'screen_members', lambda root: members)
    monkeypatch.setattr(formal, 'validation_use_count', lambda log, code, *_: int(code == used.name))
    server.formal_tuning.scan([held, used, previous, unverified], [], members)
    for d in (held, used, previous, unverified):
        detail = server.formal_tuning.detail(d.name)
        assert detail['state'] == 'held' and not detail['reviewable']
    assert '校驗' in server.formal_tuning.detail('unverified')['message']
    members['held'].update(paused=True)
    assert server.formal_tuning.detail('held')['state'] == 'paused'
    assert not (directory.parent/'docs/auto-tune').exists()
    assert not list(server.optimizer._batches())


def test_malformed_tuning_state_keeps_the_screen_catalog_readable(screen_site):
    server, _, _ = screen_site
    root = server.app.strategies_dir
    add_frozen(root, 'untuned')
    corrupt = root.parent/'.cache/tune-batch/broken/state.json'
    corrupt.parent.mkdir(parents=True)
    corrupt.write_text('[]')
    status, report = _request(server, 'GET', '/api/screen')
    assert status == 200
    rows = {r['code']: r for r in report['strategies']}
    assert 'formal_tuning' not in rows['sample']
    assert rows['untuned']['formal_tuning']['state'] == 'error'
    assert _request(server, 'GET', '/api/screen/untuned/job')[0] == 200


def test_pinned_screen_rejects_stale_fingerprint(screen_site):
    server, started, _ = screen_site
    fz = freeze_status(server.app.strategies_dir/'sample')
    request = {'code': 'sample', **{k: fz[k] for k in formal.IDENTITY}, 'sheet_sha256': 'b' * 64}
    result = server.screen_jobs.submit_batch([request], 'local', only_new=True)
    assert not result['jobs'] and '指紋' in result['rejected'][0]['reason'] and not started.is_set()


def test_uncommitted_file_is_not_treated_as_a_registered_plan(tmp_path):
    directory = add_frozen(tmp_path/'strategies', 'ordinary')
    commit_strategies(tmp_path)
    leftover = tmp_path/'docs/auto-tune/pending.json'
    leftover.parent.mkdir(parents=True)
    plan = seal({"schema": "tune_batch_manifest_v1", "manifest_id": "unpublished", "strategies": [
        {"code": directory.name, "version": 1, "core": {"entry_hour": [7, 8, 9]}}]})
    for path in (leftover, tmp_path / "docs/B類調優批次-draft.json"):
        path.write_text(json.dumps(plan))
    assert formal._Registry(tmp_path).find(directory.name, freeze_status(directory)) == (None, None)


def test_legacy_registration_survives_missing_working_copy_without_blocking_a_peer(screen_site, monkeypatch):
    server, _, _ = screen_site
    root = server.app.strategies_dir.parent
    existing = add_frozen(root / "strategies", "existing")
    peer = add_frozen(root / "strategies", "newcomer")
    commit_strategies(root)
    enable_two_rounds()
    server.screen_jobs.set_auto_enabled(True)
    monkeypatch.setattr(server.compute_pool, "can_start", lambda *a, **kw: False)
    path = root / "docs/B類調優批次-legacy.json"
    path.parent.mkdir()
    plan = seal({"schema": "tune_batch_manifest_v1", "manifest_id": "legacy", "strategies": [
        {"code": existing.name, "version": 1, "core": {"entry_hour": [7, 8, 9]}}]})
    original = json.dumps(plan).encode()
    path.write_bytes(original)
    git(root, "add", "--", str(path))
    git(root, "commit", "-qm", "Existing registration", "--", str(path))
    assert server.formal_tuning.detail(existing.name)["state"] == "manual"
    path.write_bytes(original + b"\n")
    assert server.formal_tuning.detail(existing.name)["state"] == "error"
    path.unlink()
    server.formal_tuning.scan([existing, peer], [], {})
    new_plans = list((root / "docs/auto-tune").glob("*.json"))
    assert [json.loads(p.read_bytes())["strategies"][0]["code"] for p in new_plans] == [peer.name]
    assert server.formal_tuning.detail(existing.name)["state"] == "error"
    path.write_bytes(original)
    assert server.formal_tuning.detail(existing.name)["state"] == "manual"


def test_only_active_registered_retune_can_explain_a_transient_change(screen_site):
    import fcntl
    from fx.operations.tune_registration import register

    server, _, _ = screen_site
    directory = add_frozen(server.app.strategies_dir, 'upgrading')
    current = freeze_status(directory)
    root = directory.parent.parent
    commit_strategies(root)
    path = register(root, directory, current)
    digest = formal._canonical_sha(json.loads(path.read_text()))
    stage = {'phase': 'retune', 'plateau': {'status': 'selected', 'params': {'stop_pips': 10}}}
    state = {'manifest_path': str(path.relative_to(root)), 'manifest_sha256': digest,
             'strategies': {directory.name: stage}}
    checkpoint = root/'.cache/tune-batch'/digest[:12]/'state.json'
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_text(json.dumps(state))
    sample = server.app.strategies_dir/'sample'
    pause = checkpoint.parent/'pause.json'
    pause.write_text('{}')
    assert server.formal_tuning.native_candidates([sample, directory]) == [sample]
    pause.unlink()
    code = directory/'strategy.py'
    original = code.read_text()
    code.write_text(original + '\n# new parameters in verification\n')
    endpoint = '/api/screen/upgrading/job'
    owner = checkpoint.parent/'runner.owner'
    with (checkpoint.parent/'runner.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        owner.write_text(json.dumps({'pid': os.getpid()}))
        advertised = _request(server, 'GET', endpoint)[1]['formal_tuning']
        assert advertised['retune_in_progress'] is True
        assert advertised['source_freeze'] == {k: current[k] for k in formal.IDENTITY}
        owner.unlink()
    assert 'formal_tuning' not in _request(server, 'GET', endpoint)[1]
    code.write_text(original)
    state['strategies'][directory.name] = {'phase': 'done'}
    checkpoint.write_text(json.dumps(state))
    detail = server.formal_tuning.detail(directory.name)
    assert detail['state'] == 'error' and '收據' in detail['message']
    state['manifest_path'] = 'docs/missing-plan.json'
    checkpoint.write_text(json.dumps(state))
    detail = server.formal_tuning.detail(directory.name)
    assert detail['state'] == 'error' and '原始登記清單' in detail['message']


# ── 2026-12-06 審查 #1：人工升版不經自動登記接回正式送篩 ────────────────────────────
def bump_version(directory, rationale=None):
    """Freeze v2 of a class-B fixture, optionally with the upgrade record `retune` writes."""
    from fx.stratgen.sheet import file_sha256, sheet_sha256

    sheet = directory / '規則單.md'
    sheet.write_text(sheet.read_text().replace('| 版本 | 1 |', '| 版本 | 2 |')
                     .replace('| entry_hour | 8 |', '| entry_hour | 9 |'))
    code = directory / 'strategy.py'
    code.write_text(code.read_text().replace('"entry_hour": 8', '"entry_hour": 9'))
    f = directory / '凍結.json'
    doc = json.loads(f.read_text())
    old = doc['current']
    new = dict(old, version=2, sheet_sha256=sheet_sha256(sheet), code_sha256=file_sha256(code))
    doc['current'] = new
    doc['history'] = [{k: old[k] for k in ('version', 'date', 'sheet_sha256', 'code_sha256')},
                      {k: new[k] for k in ('version', 'date', 'sheet_sha256', 'code_sha256')}]
    f.write_text(json.dumps(doc, ensure_ascii=False))
    (directory / '校驗記錄.json').write_text(json.dumps({'passed': True, **{k: new[k] for k in formal.FINGERPRINT}}))
    if rationale is not None:
        (directory / f'screen_v2_upgrade_{directory.name}_v2.json').write_text(json.dumps({
            'schema': 'screen_v2_upgrade_reason_v1', 'change_category': 'rule_parameter_adjustment',
            'from_strategy_code': directory.name, 'from_version': 1, 'target_version_id': f'{directory.name}:v2',
            'from_sheet_sha256': old['sheet_sha256'], 'from_code_sha256': old['code_sha256'],
            'rationale': rationale}, ensure_ascii=False))
    root = directory.parent.parent
    git(root, 'add', '--', 'strategies')
    git(root, 'commit', '-qm', f'{directory.name} v2')
    return new


def _plans(root, code):
    return sorted(p.name for p in (root / 'docs/auto-tune').glob(f'{code}-v*.json'))


def _ready(server, monkeypatch):
    enable_two_rounds()
    server.screen_jobs.set_auto_enabled(True)
    monkeypatch.setattr(server.compute_pool, 'can_start', lambda *a, **k: False)


def test_manual_retune_version_is_held_instead_of_auto_registered(screen_site, monkeypatch):
    server, _, _ = screen_site
    root = server.app.strategies_dir.parent
    manual = add_frozen(server.app.strategies_dir, 'manual_up')
    fresh = add_frozen(server.app.strategies_dir, 'plain_v2')
    commit_strategies(root)
    _ready(server, monkeypatch)
    bump_version(manual, rationale='在一般回測頁試過 entry_hour=9 比較好')
    bump_version(fresh)            # A re-frozen version that never had an upgrade or a plan.
    server.formal_tuning.scan([manual, fresh], [], {})
    assert _plans(root, 'manual_up') == []
    detail = server.formal_tuning.detail('manual_up')
    assert detail['state'] == 'held' and detail['message'] == formal.MANUAL_UPGRADE
    assert _plans(root, 'plain_v2') == [p for p in _plans(root, 'plain_v2') if p.startswith('plain_v2-v2-')] != []


def test_new_version_after_formal_tuning_is_not_auto_registered_again(screen_site, monkeypatch):
    from fx.operations.tune_registration import register

    server, _, _ = screen_site
    root = server.app.strategies_dir.parent
    failed = add_frozen(server.app.strategies_dir, 'failed_fam')
    tuned = add_frozen(server.app.strategies_dir, 'tuned_fam')
    commit_strategies(root)
    _ready(server, monkeypatch)
    plans = {d.name: register(root, d, freeze_status(d)) for d in (failed, tuned)}
    state_dir = root / '.cache/tune-batch'
    path = plans['failed_fam']
    digest = formal._canonical_sha(json.loads(path.read_text()))
    (state_dir / digest[:12]).mkdir(parents=True)
    (state_dir / digest[:12] / 'state.json').write_text(json.dumps({
        'manifest_path': path.relative_to(root).as_posix(), 'manifest_sha256': digest,
        'strategies': {'failed_fam': {'phase': 'first_batch_fail'}}}))
    # First-batch-failed family: a re-freeze without an upgrade record is not auto-tuned again.
    bump_version(failed)
    # The registered runner's own upgrade whose checkpoint was lost.
    rel = plans['tuned_fam'].relative_to(root).as_posix()
    sha = formal._canonical_sha(json.loads(plans['tuned_fam'].read_text()))
    bump_version(tuned, rationale=f'B 類第一批：只在調參段 2015-01-01～2021-01-01 跑事前登記的網格，取高原中心；'
                                  f'批次清單 {rel}（sha256 {sha[:16]}）')
    server.formal_tuning.scan([failed, tuned], [], {})
    assert [p for p in _plans(root, 'failed_fam') if '-v2-' in p] == []
    assert server.formal_tuning.detail('failed_fam')['message'] == formal.LATER_VERSION
    # The runner's upgrade is recognised (not a manual retune) and keeps pointing at the original receipt.
    assert [p for p in _plans(root, 'tuned_fam') if '-v2-' in p] == []
    assert '原調優清單升版' in server.formal_tuning.detail('tuned_fam')['message']


def test_registry_is_reused_while_head_and_checkpoints_are_unchanged(screen_site, monkeypatch):
    server, _, _ = screen_site
    root = server.app.strategies_dir.parent
    directory = add_frozen(server.app.strategies_dir, 'cached')
    commit_strategies(root)
    _ready(server, monkeypatch)
    server.formal_tuning.scan([directory], [], {})
    first = formal._Registry.load(root)
    calls = []
    run = formal.subprocess.run
    monkeypatch.setattr(formal.subprocess, 'run', lambda *a, **k: calls.append(a) or run(*a, **k))
    for _ in range(3):
        server.formal_tuning.detail('cached')
        assert formal._Registry.load(root) is first
    assert calls == []
    checkpoint, = (root / '.cache/tune-batch').glob('*/state.json')
    checkpoint.write_text(checkpoint.read_text() + '\n')
    assert formal._Registry.load(root) is not first and calls


def test_retuning_probe_never_takes_the_runner_lock(screen_site, monkeypatch):
    import fcntl

    server, _, _ = screen_site
    root = server.app.strategies_dir.parent
    registry = formal._Registry(root)
    lock = root / '.cache/tune-batch/abc/runner.lock'
    lock.parent.mkdir(parents=True)
    lock.touch()
    path = root / 'docs/auto-tune/x.json'
    registry.retune_locks[path] = lock
    monkeypatch.setattr(fcntl, 'flock', lambda *a: (_ for _ in ()).throw(AssertionError('probe locked')))
    assert registry.retuning(path) is False
    (lock.parent / 'runner.owner').write_text(json.dumps({'pid': os.getpid()}))
    assert registry.retuning(path) is True


def test_unclaimed_research_manifest_is_not_advanced_by_the_background_scan(screen_site, monkeypatch):
    from fx.operations.tune_registration import register

    server, _, _ = screen_site
    root = server.app.strategies_dir.parent
    directory = add_frozen(server.app.strategies_dir, 'nominated')
    commit_strategies(root)
    _ready(server, monkeypatch)
    register(root, directory, freeze_status(directory),
             research_candidate={'request_sha256': 'c' * 64, 'params': {'entry_hour': 8, 'stop_pips': 20.0, 'hold': 1}})
    server.formal_tuning.scan([directory], [], {})
    assert not (root / '.cache/tune-batch').exists()
    detail = server.formal_tuning.detail('nominated')
    assert detail['state'] == 'held' and '研究提名' in detail['message']


def test_only_an_approved_research_nomination_vouches_for_its_upgrade(tmp_path):
    root = tmp_path
    directory = add_frozen(root / 'strategies', 'research_up')
    commit_strategies(root)
    receipt = 'docs/research-promotions/research_up-v1.json'
    rationale = f'人工提名調參段研究 abcdef012345 案例 03，收據 {receipt}；固定本組參數，再由事前登記的固定手數正式高原與 B 類門檻獨立複核。'
    nomination = {'schema': 'manual_research_nomination_v1', 'code': 'research_up', 'target_version': 2,
                  'source': {'version': 1}, 'rationale': rationale, 'request_sha256': 'd' * 64}
    (root / receipt).parent.mkdir(parents=True)
    (root / receipt).write_text(json.dumps(nomination, ensure_ascii=False))
    git(root, 'add', '--', receipt)
    current = bump_version(directory, rationale=rationale)
    status = root / '.cache/research-promotions/research_up-v1.json'
    status.parent.mkdir(parents=True)
    for state, expected in (('blocked', formal.MANUAL_UPGRADE), ('approved', None)):
        status.write_text(json.dumps({'state': state, 'request_sha256': 'd' * 64}))
        assert formal._Registry(root).provenance(directory, current) == expected
    other = add_frozen(root / 'strategies', 'copied_reason')
    git(root, 'add', '--', 'strategies')
    git(root, 'commit', '-qm', 'other')
    assert formal._Registry(root).provenance(other, bump_version(other, rationale=rationale)) == formal.MANUAL_UPGRADE
