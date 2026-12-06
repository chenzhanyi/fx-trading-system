"""Regressions at the boundaries of automatic tuning, formal screening and the dashboard."""
import json
from threading import Event
from types import SimpleNamespace

import yaml

from fx.operations.batches import BatchOperations
from fx.stratgen.freeze import freeze_status
from fx.screen import v2_rules
from fx.web import formal_tuning as formal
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
    assert view('fixed_only')['state'] == 'review' and not view('fixed_only')['reviewable']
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
    assert len(list((directory.parent/'docs/auto-tune').glob('*.json'))) == 2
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
    monkeypatch.setattr(server.optimizer, 'get', lambda *args: {
        'completed': 3, 'failed': 2, 'total': 4, 'worker': 'windows-office'})
    view = lambda: _request(server, 'GET', '/api/screen/progress/tuning')[1]
    assert '已有成績 1／4 組，執行失敗 2 組' in view()['message']
    stage.update(phase='scan', scans={'entry_hour': {'state': 'done'}, 'stop_pips': {'state': 'submitted'}})
    checkpoint.write_text(json.dumps(state))
    assert '已完成 1／2 項。 正在掃描 stop_pips' in view()['message']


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
    with (checkpoint.parent/'runner.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        advertised = _request(server, 'GET', endpoint)[1]['formal_tuning']
        assert advertised['retune_in_progress'] is True
        assert advertised['source_freeze'] == {k: current[k] for k in formal.IDENTITY}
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
