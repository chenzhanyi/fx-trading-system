"""B 類調優批次執行器：清單不可變、預檢、輪流分派與併發上限、高原→掃描→標記→升版→送篩、續跑與暫停。"""
import copy
import fcntl
import hashlib
import itertools
import json
import subprocess

import pytest

from fx.operations.tune_batch import (TuneBatchError, TuneBatchRunner, eval_constraint, load_manifest,
                                      preflight)

TUNE = ("2015-01-01", "2021-01-01")
DEFAULTS = {"a": {"fast": 10, "slow": 30, "rr": 2.0}, "b": {"fast": 10, "slow": 30, "rr": 2.0},
            "c": {"fast": 10, "slow": 30, "rr": 2.0}}


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def seal(data):
    body = {k: v for k, v in data.items() if k != "manifest_sha256"}
    data["manifest_sha256"] = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                                        separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return data


def entry(code, **kw):
    return {"code": code, "version": 1, "symbol": "EURUSD",
            "core": {"fast": [6, 8, 10, 12, 14, 16, 18], "slow": [25, 30, 35]},
            "non_core_scan": {"rr": [1.5, 2.5, 3.0]}, "constraints": ["fast < slow"], **kw}


def make_repo(tmp_path, strategies, *, commit=True, **extra):
    root = tmp_path / "repo"
    root.mkdir()
    git(tmp_path, "init", str(root))
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "user.name", "T")
    data = seal({"schema": "tune_batch_manifest_v1", "manifest_id": "test-batch", "strategies": strategies, **extra})
    path = root / "docs" / "tune.json"
    path.parent.mkdir()
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    if commit:
        git(root, "add", "-A")
        git(root, "commit", "-m", "manifest")
    return root, path


class FakeClient:
    def __init__(self, scores, polls=1):
        self.scores, self.polls = scores, polls
        self.batches, self.submits, self.screens = {}, [], []
        self.inflight_max = 0
        self.screen_rejections = []
        self.versions = {}

    def _inflight(self):
        return sum(b["status"] in ("queued", "running") for b in self.batches.values())

    def optimize_submit(self, code, body):
        bid = f"{len(self.batches) + 1:012x}"
        names = list(body["values"])
        defaults = DEFAULTS[code]
        combos = [dict(defaults)] + [{**defaults, **dict(zip(names, c))}
                                    for c in itertools.product(*(body["values"][n] for n in names))]
        seen, cases = set(), []
        for i, p in enumerate(combos):
            key = tuple(sorted(p.items()))
            if key in seen:
                continue
            seen.add(key)
            cases.append({"id": f"{len(cases) + 1:02}", "params": p, "baseline": i == 0, "status": "queued"})
        self.batches[bid] = {"id": bid, "strategy": code, "version": self.versions.get(code, 1),
                             "basis": body["basis"], "start": body["start"], "end": body["end"], "status": "queued",
                             "client_ref": body["client_ref"], "worker": body["worker"], "cases": cases,
                             **{k: body["expected_" + k] for k in ("sheet_sha256", "code_sha256") if "expected_" + k in body},
                             "left": self.polls}
        self.submits.append((code, copy.deepcopy(body)))
        self.inflight_max = max(self.inflight_max, self._inflight())
        return copy.deepcopy(self.batches[bid])

    def optimize_describe(self, code):
        return {"batches": [{k: v for k, v in b.items() if k != "cases"} for b in self.batches.values()
                            if b["strategy"] == code]}

    def optimize_get(self, code, bid):
        b = self.batches[bid]
        if b["status"] in ("queued", "running"):
            if b["left"] > 0:
                b["left"] -= 1
                b["status"] = "running"
            else:
                for c in b["cases"]:
                    e, n = self.scores[code](c["params"])
                    c.update(status="done", pips={"expectancy_pips": e, "n_trades": n})
                b["status"] = "done"
        return copy.deepcopy(b)

    def screen_submit(self, items, worker="auto"):
        self.screen_workers = getattr(self, "screen_workers", []) + [worker]
        if self.screen_rejections:
            return {"jobs": [], "rejected": [self.screen_rejections.pop(0)]}
        self.screens.append(items)
        return {"jobs": [{"id": f"{len(self.screens):012x}", "state": "queued", **items[0]}],
                "rejected": []}

    def screen_job(self, code):
        return {"code": code, "id": None, "version": self.versions.get(code, 1), "state": "idle", "record_state": "none"}


def plateau_score(params):          # 高原在 fast=12 附近；rr=3.0 明顯更好
    e = 3.0 - 0.4 * abs(params["fast"] - 12) + (2.0 if params["rr"] == 3.0 else 0.0)
    return e, 80


def losing(params):
    return -1.0, 80


def runner_for(root, path, client, retunes, **kw):
    def retune_fn(code_dir, changes, *, reason, symbol, expected_version, progress):
        retunes.append({"code": code_dir.name, "changes": changes, "reason": reason, "expected": expected_version})
        client.versions[code_dir.name] = expected_version + 1
        return {"from_version": expected_version, "to_version": expected_version + 1, "params": changes,
                "reason_doc": "x", "reason_commit": "c", "backup_dir": "b", "ruling_id": "Q9"}

    def fake_preflight(e):
        return {"symbol": "EURUSD", "defaults": dict(DEFAULTS[e["code"]]), "family_id": e["code"]}

    return TuneBatchRunner(path, repo_root=root, state_dir=root / ".cache" / "tb", client=client,
                           strategies_dir=root / "strategies", preflight_fn=kw.pop("preflight_fn", fake_preflight),
                           retune_fn=retune_fn, tune_range=TUNE, progress=lambda *_: None, sleep=lambda *_: None, **kw)


def test_manifest_must_be_committed_and_hash_sealed(tmp_path):
    root, path = make_repo(tmp_path, [entry("a")], commit=False)
    with pytest.raises(TuneBatchError, match="尚未提交"):
        load_manifest(path, root)
    git(root, "add", "-A")
    git(root, "commit", "-m", "m")
    data, sha = load_manifest(path, root)
    assert sha == data["manifest_sha256"]
    tampered = json.loads(path.read_text(encoding="utf-8"))
    tampered["strategies"][0]["version"] = 2
    path.write_text(json.dumps(tampered), encoding="utf-8")
    git(root, "commit", "-am", "tamper")
    with pytest.raises(TuneBatchError, match="manifest_sha256"):
        load_manifest(path, root)


def test_full_run_plateau_scan_mark_retune_and_screen(tmp_path):
    root, path = make_repo(tmp_path, [entry("a"), entry("b")], max_concurrent=1)
    client = FakeClient({"a": plateau_score, "b": losing})
    retunes = []
    r = runner_for(root, path, client, retunes)
    status = r.run(poll_seconds=0)
    assert status["strategies"]["a"]["phase"] == "done"
    assert status["strategies"]["b"]["phase"] == "first_batch_fail"
    assert client.inflight_max == 1                                # 併發上限
    workers = [body["worker"] for _, body in client.submits]
    assert workers[:3] == ["windows-office", "windows-mt4", "windows-office"]
    for _, body in client.submits:
        assert body["basis"] == "screen" and (body["start"], body["end"]) == TUNE and body["mode"] == "manual"
    st = r.state["strategies"]["a"]
    assert st["plateau"]["params"] == {"fast": 12, "slow": 30}     # 鄰域平均最佳，離預設最近
    assert st["expand"]["params"] == ["rr"]                        # rr=3.0 比基準高 20% 以上
    assert retunes == [{"code": "a", "changes": {"fast": 12}, "reason": r.default_reason(r.entries["a"]),
                        "expected": 1}]
    assert client.screens == [[{"code": "a", "version": 2}]]
    assert st["screen"]["job_id"]
    raw = (root / ".cache" / "tb" / "state.json").read_text(encoding="utf-8")
    assert "validate" not in raw and "驗證段" not in raw
    # b 不賺錢：沒有掃描、沒有升版、沒有送篩
    assert not any(code == "b" for code, body in client.submits if body["client_ref"].endswith("rr"))


def test_centre_equal_to_default_skips_retune_and_screens_current_version(tmp_path):
    root, path = make_repo(tmp_path, [entry("c", non_core_scan={}, core={"fast": [4, 6, 8, 10, 12, 14, 16]})])
    client = FakeClient({"c": lambda p: (2.0 - 0.3 * abs(p["fast"] - 10), 50)})
    retunes = []
    status = runner_for(root, path, client, retunes).run(poll_seconds=0)
    assert status["strategies"]["c"]["phase"] == "done" and retunes == []
    assert client.screens == [[{"code": "c", "version": 1}]]


def test_resume_after_interrupted_submission_adopts_by_client_ref(tmp_path):
    root, path = make_repo(tmp_path, [entry("a")])
    client = FakeClient({"a": plateau_score}, polls=5)
    retunes = []
    r = runner_for(root, path, client, retunes)
    r.run(poll_seconds=0, once=True)
    assert len(client.submits) == 1
    # 模擬「提交成功但檢查點沒寫完」：把 job 改回 submitting
    state = json.loads((root / ".cache" / "tb" / "state.json").read_text(encoding="utf-8"))
    state["strategies"]["a"]["grid"].update(state="submitting")
    del state["strategies"]["a"]["grid"]["batch_id"]
    (root / ".cache" / "tb" / "state.json").write_text(json.dumps(state), encoding="utf-8")
    r2 = runner_for(root, path, client, retunes)
    status = r2.run(poll_seconds=0)
    assert status["strategies"]["a"]["phase"] == "done"
    grid_submits = [b for _, b in client.submits if b["client_ref"].endswith("-grid")]
    assert len(grid_submits) == 1                                  # 沒有重複提交


def test_pause_stops_at_safe_point_and_run_resumes(tmp_path):
    root, path = make_repo(tmp_path, [entry("a")])
    client = FakeClient({"a": plateau_score})
    retunes = []
    r = runner_for(root, path, client, retunes)
    r.request_pause()
    assert r.status()["paused"]
    # pause 標記在 run 開始時清除；在循環裡收到的暫停才會停
    calls = {"n": 0}
    real_step = r.step

    def step_then_pause():
        calls["n"] += 1
        out = real_step()
        r.request_pause()
        return out
    r.step = step_then_pause
    status = r.run(poll_seconds=0)
    assert calls["n"] == 1 and status["paused"]
    assert status["strategies"]["a"]["phase"] != "done"
    status = runner_for(root, path, client, retunes).run(poll_seconds=0)
    assert status["strategies"]["a"]["phase"] == "done" and not status["paused"]


def test_screen_queue_full_waits_then_submits(tmp_path):
    root, path = make_repo(tmp_path, [entry("c", non_core_scan={})])
    client = FakeClient({"c": lambda p: (2.0, 50)})
    client.screen_rejections = [{"http_status": 429, "status": "rejected", "reason": "佇列滿"}]
    r = runner_for(root, path, client, [])
    r.run(poll_seconds=0, once=True)
    r.run(poll_seconds=0, once=True)
    assert r.state["strategies"]["c"]["phase"] in ("screen", "done")
    status = r.run(poll_seconds=0)
    assert status["strategies"]["c"]["phase"] == "done" and len(client.screens) == 1


def test_preflight_failure_refuses_only_that_strategy(tmp_path):
    root, path = make_repo(tmp_path, [entry("a"), entry("c", non_core_scan={})])
    client = FakeClient({"a": plateau_score, "c": lambda p: (2.0, 50)})

    def picky(e):
        if e["code"] == "a":
            raise TuneBatchError("a：不是 B 類")
        return {"symbol": "EURUSD", "defaults": dict(DEFAULTS["c"]), "family_id": "c"}
    status = runner_for(root, path, client, [], preflight_fn=picky).run(poll_seconds=0)
    assert status["strategies"]["a"]["phase"] == "refused" and "B 類" in status["strategies"]["a"]["error"]
    assert status["strategies"]["c"]["phase"] == "done"


def test_constraint_evaluator_is_restricted():
    assert eval_constraint("fast < slow", {"fast": 1, "slow": 2})
    assert not eval_constraint("fast + 5 <= slow and slow < 100", {"fast": 1, "slow": 5})
    assert eval_constraint("1 < fast < 3", {"fast": 2})
    for bad in ("__import__('os')", "fast.real < 2", "[fast][0] < 2"):
        with pytest.raises(TuneBatchError):
            eval_constraint(bad, {"fast": 1})
    with pytest.raises(TuneBatchError, match="未知參數"):
        eval_constraint("nope < 1", {"fast": 1})


# ── 真實預檢（示例策略副本） ────────────────────────────
@pytest.fixture
def demo_repo(tmp_path):
    from fx.data import config
    from fx.stratgen.freeze import freeze
    from fx.stratgen.lint import lint
    from fx.stratgen.verify import verify
    from conftest import random_walk_m1
    from stratgen_util import SYNTH_TUNE, copy_demo

    root = tmp_path / "repo"
    d = copy_demo(root / "strategies")
    m1 = random_walk_m1(start="2024-03-01", days=5, seed=21)
    verify(d, "2024-03-04", "2024-03-06", m1=m1, segments=SYNTH_TUNE, spec=config.symbol("EURUSD"),
           lint_report=lint(d), progress=lambda *_: None)
    freeze(d)
    payload = json.loads((d / "凍結.json").read_text(encoding="utf-8"))
    payload["current"]["screen_v2"] = {"classification": "B", "family_id": "demo"}
    (d / "凍結.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    git(tmp_path, "init", str(root))
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "user.name", "T")
    git(root, "add", "-A")
    git(root, "commit", "-m", "v1")
    return root


def demo_entry(**kw):
    base = {"code": "ma_cross_demo", "version": 1, "symbol": "EURUSD",
            "core": {"fast": [6, 8, 10, 12], "slow": [25, 30, 35]}, "non_core_scan": {"rr": [1.5, 3.0]},
            "constraints": ["fast < slow"]}
    base.update(kw)
    return base


def test_real_preflight_accepts_valid_entry(demo_repo):
    info = preflight(demo_entry(), strategies_dir=demo_repo / "strategies", repo_root=demo_repo)
    assert info["symbol"] == "EURUSD" and info["defaults"] == {"fast": 10, "slow": 30, "rr": 2.0}


@pytest.mark.parametrize(("patch", "msg"), [
    ({"version": 2}, "v1"),
    ({"symbol": "XAUUSD"}, "品種"),
    ({"core": {"fast": [6.5, 8]}}, "整數"),
    ({"core": {"fast": [1, 8]}}, "允許範圍"),
    ({"core": {"fast": [8]}}, "至少兩個"),
    ({"core": {"fast": [6, 8], "rr": [1.0, 2.0]}, "non_core_scan": {"rr": [3.0]}}, "同時在"),
    ({"core": {"fast": list(range(2, 20)), "slow": [25, 30]}}, "超過"),
    ({"core": {"fast": [6, 8], "slow": [21, 25]}, "constraints": ["fast + 15 < slow"]}, "約束"),
    ({"non_core_scan": {"rr": [2.0]}}, "全等於預設值"),
    ({"core": {"nope": [1, 2]}}, "不在參數表"),
])
def test_real_preflight_rejections(demo_repo, patch, msg):
    with pytest.raises(TuneBatchError, match=msg):
        preflight(demo_entry(**patch), strategies_dir=demo_repo / "strategies", repo_root=demo_repo)


def test_real_preflight_requires_class_b_and_rejects_switches(demo_repo):
    d = demo_repo / "strategies" / "ma_cross_demo"
    payload = json.loads((d / "凍結.json").read_text(encoding="utf-8"))
    payload["current"]["screen_v2"]["classification"] = "A"
    (d / "凍結.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(TuneBatchError, match="B 類"):
        preflight(demo_entry(), strategies_dir=demo_repo / "strategies", repo_root=demo_repo)


def test_local_worker_is_submitted_without_station(tmp_path):
    # "local"＝本機：提交給調優接口時不帶工作站（接口以 None 表示本機）
    root, path = make_repo(tmp_path, [entry("a"), entry("b")], workers=["local", "windows-office"], max_concurrent=1)
    client = FakeClient({"a": losing, "b": losing})
    r = runner_for(root, path, client, [])
    r.run(poll_seconds=0)
    workers = [body["worker"] for _, body in client.submits]
    assert workers[:2] == [None, "windows-office"]


def test_screen_worker_option_routes_screening(tmp_path):
    # 驗證段開算前即記為已用：網絡不穩時可指定本機送篩選
    root, path = make_repo(tmp_path, [entry("a")], max_concurrent=1)
    client = FakeClient({"a": plateau_score})
    r = runner_for(root, path, client, [])
    r.screen_worker = "local"
    r.run(poll_seconds=0)
    assert client.screen_workers == ["local"]


@pytest.mark.parametrize("partial", [False, True])
def test_verified_prelaunch_retry_tracks_original_grid_and_respects_admission(tmp_path, partial):
    root, path = make_repo(tmp_path, [entry("b")], workers=["windows-office", "local"])
    client = FakeClient({"b": losing})
    runner = runner_for(root, path, client, [])
    runner.tick()
    grid = runner.state["strategies"]["b"]["grid"]
    batch_id = grid["batch_id"]
    batch = client.batches[batch_id]
    batch.update(status="done" if partial else "failed")
    for index, case in enumerate(batch["cases"]):
        case["status"] = "done" if partial and index % 2 else "failed"
    calls = []

    def requeue(code, same_id, ref):
        calls.append((code, same_id, ref))
        batch.update(status="queued", worker=None, upload_recovery={"previous_worker": "windows-office"})
        for case in batch["cases"]:
            if case["status"] == "failed":
                case["status"] = "queued"
        return copy.deepcopy(batch)

    client.retry_unstarted_uploads = requeue
    runner.tick(can_submit=lambda *_: False)
    assert not calls
    runner.tick(can_submit=lambda *_: True)
    resumed = runner_for(root, path, client, [])
    resumed.run(poll_seconds=0)
    assert calls == [("b", batch_id, grid["client_ref"])]
    saved = resumed.state["strategies"]["b"]
    assert saved["grid"]["worker"] == "local" and saved["grid"]["batch_id"] == batch_id
    assert saved["phase"] == "first_batch_fail" and len(client.submits) == 1 and not client.screens


def test_market_change_does_not_replace_original_memory_pause_when_owner_restarts(tmp_path):
    root, path = make_repo(tmp_path, [entry("b")])
    client = FakeClient({"b": losing}, polls=2)
    runner = runner_for(root, path, client, [])
    runner.tick()
    grid = runner.state["strategies"]["b"]["grid"]
    batch = client.batches[grid["batch_id"]]
    batch.update(status="paused", message="Windows 工作站記憶體不足，已暫停派發這批調優。",
                 pause_reason="out_of_memory", retry_blocked_reason="調參行情已更新")
    batch["cases"][0].update(status="failed", error_kind="out_of_memory", message=batch["message"])
    client.retry_failed_cases = lambda *_: pytest.fail("changed market cannot be resumed")
    grid["message"] = batch["retry_blocked_reason"]
    runner._save()
    recovered = runner_for(root, path, client, [])
    recovered.tick()
    reread = runner_for(root, path, client, []).state["strategies"]["b"]["grid"]
    assert reread["message"] == batch["message"] and reread["state"] == "submitted"
    assert len(client.submits) == 1 and not client.screens


def test_stamped_memory_pause_observes_permission_and_adopts_persisted_retry_after_lost_reply(tmp_path):
    root, path = make_repo(tmp_path, [entry("b")])
    client = FakeClient({"b": losing}, polls=2)
    runner = runner_for(root, path, client, [])
    runner.tick()
    grid = runner.state["strategies"]["b"]["grid"]
    batch = client.batches[grid["batch_id"]]
    batch.update(status="paused", message="工作站記憶體不足")
    batch["cases"][0].update(status="failed", error_kind="out_of_memory", message=batch["message"])
    attempts = []

    def retry(code, batch_id, ref):
        assert (code, batch_id, ref) == ("b", batch["id"], grid["client_ref"])
        attempts.append(ref)
        batch.update(status="queued", case_retries=2, left=2)
        batch["cases"][0].update(status="queued", message="")
        raise TimeoutError("lost reply")

    client.retry_failed_cases = retry
    runner.tick()
    batch["pause_reason"] = "operator"
    runner.tick()
    batch["pause_reason"] = "out_of_memory"
    runner.tick(can_submit=lambda *_: False)
    assert attempts == []
    runner.tick(can_submit=lambda *_: True)
    assert attempts == [grid["client_ref"]]
    recovered = runner_for(root, path, client, [])
    recovered.tick()
    assert recovered.state["strategies"]["b"]["grid"]["case_retries"] == 2
    batch.update(status="paused", message="再次缺少記憶體", pause_reason="out_of_memory")
    batch["cases"][0].update(status="failed", error_kind="out_of_memory", message=batch["message"])
    recovered.tick()
    assert len(attempts) == len(client.submits) == 1 and not client.screens


def test_workers_override_changes_only_where_jobs_run(tmp_path):
    root, path = make_repo(tmp_path, [entry("a"), entry("b")], max_concurrent=1)
    client = FakeClient({"a": losing, "b": losing})
    r = runner_for(root, path, client, [])
    r.workers = ["local"]
    r.run(poll_seconds=0)
    assert {body["worker"] for _, body in client.submits} == {None}


def test_tick_respects_pause_contention_capacity_and_refreshes_checkpoint(tmp_path):
    root, path = make_repo(tmp_path, [entry("b")], workers=["local", "windows-office"])
    client = FakeClient({"b": losing}, polls=0)
    runner = runner_for(root, path, client, [])
    stale = runner_for(root, path, client, [])
    runner.request_pause()
    assert stale.tick()["paused"] and not stale.state_path.exists()
    (runner.state_dir / "pause.json").unlink()
    with (runner.state_dir / "runner.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert stale.tick()["runner_busy"] and not stale.state_path.exists()
    assert runner.tick(can_submit=lambda *_: False)["counts"] == {"pending": 1}
    assert runner.tick(choose_worker=lambda *_: None)["counts"] == {"grid": 1}
    assert not client.submits

    def choose(code, allowed):
        assert (code, allowed) == ("b", ("local", "windows-office"))
        return "local"
    assert runner.tick(choose_worker=choose)["counts"] == {"first_batch_fail": 1}
    before = runner.state_path.read_bytes()
    assert stale.tick(choose_worker=lambda *_: pytest.fail("terminal worker selection"))["counts"] == {"first_batch_fail": 1}
    assert stale.state_path.read_bytes() == before
    assert len(client.submits) == 1 and client.submits[0][1]["worker"] is None


@pytest.mark.parametrize("lost_response", [True, False])
def test_tick_reconciles_lost_optimizer_response_and_queue_capacity(tmp_path, monkeypatch, lost_response):
    from fx.web.api import ApiError

    root, path = make_repo(tmp_path, [entry("b")])
    client = FakeClient({"b": losing}, polls=0)
    runner = runner_for(root, path, client, [])
    submit = client.optimize_submit
    def uncertain(code, body):
        if lost_response:
            submit(code, body)
            raise ConnectionResetError("回覆中斷")
        raise ApiError(409, "調優隊列已滿")
    monkeypatch.setattr(client, "optimize_submit", uncertain)
    assert runner.tick()["counts"] == {"grid": 1}
    assert runner.state["strategies"]["b"]["grid"]["state"] == "submitting"
    monkeypatch.setattr(client, "optimize_submit", submit)
    assert runner.tick()["counts"] == {"first_batch_fail": 1}
    assert len(client.submits) == 1 and client.submits[0][1]["expected_version"] == 1


def test_rejected_submission_does_not_reserve_remaining_batch_capacity(tmp_path, monkeypatch):
    from fx.web.api import ApiError

    root, path = make_repo(tmp_path, [entry("a"), entry("b")], max_concurrent=1)
    client = FakeClient({"b": losing}, polls=0)
    submit = client.optimize_submit
    def reject_first(code, body):
        if code == "a":
            raise ApiError(409, "凍結版本與調優登記不符")
        return submit(code, body)
    monkeypatch.setattr(client, "optimize_submit", reject_first)
    runner = runner_for(root, path, client, [])
    assert runner.tick()["counts"] == {"error": 1, "first_batch_fail": 1}
    assert [code for code, _ in client.submits] == ["b"]


@pytest.mark.parametrize("fault", ["missing", "duplicate", "failed", "wrong_version", "short_window"])
def test_incomplete_or_wrong_optimizer_batch_never_rules_out_strategy(tmp_path, monkeypatch, fault):
    root, path = make_repo(tmp_path, [entry("b")])
    client = FakeClient({"b": losing}, polls=0)
    original = client.optimize_get
    def incomplete(code, batch_id):
        batch = original(code, batch_id)
        if fault == "wrong_version":
            batch["version"] = 2
        elif fault == "short_window":
            batch["start"] = "2015-01-02"
        elif fault == "failed":
            batch["cases"][0].update(status="failed", message="工作站運行出錯")
        elif fault == "duplicate":
            batch["cases"][-1] = batch["cases"][0]
        else:
            batch["cases"].pop()
        return batch
    monkeypatch.setattr(client, "optimize_get", incomplete)
    result = runner_for(root, path, client, []).tick()
    assert result["counts"] == {"error": 1} and not client.screens


@pytest.mark.parametrize("reason", [("rejected", "篩選佇列最多可容納 100 個進行中的任務"),
                                    ("deferred", "等待空閒自動篩選派工")])
def test_public_screen_rejection_without_http_status_waits(tmp_path, reason):
    root, path = make_repo(tmp_path, [entry("c", non_core_scan={})])
    client = FakeClient({"c": lambda _: (2.0, 50)}, polls=0)
    client.screen_rejections.append({"status": reason[0], "reason": reason[1]})
    runner = runner_for(root, path, client, [])
    assert runner.tick()["counts"] == {"screen": 1}
    assert runner.tick()["counts"] == {"done": 1} and len(client.screens) == 1


@pytest.mark.parametrize("bad", [{"id": None}, {"state": "cancelled"}, {"version": 2}, {"code": "other"}])
def test_invalid_screen_post_receipt_is_never_accepted(tmp_path, monkeypatch, bad):
    root, path = make_repo(tmp_path, [entry("c", non_core_scan={})])
    client = FakeClient({"c": lambda _: (2.0, 50)}, polls=0)
    monkeypatch.setattr(client, "screen_submit", lambda *_, **kw: {
        "jobs": [{"id": "123abc000123", "code": "c", "version": 1, "state": "queued", **bad}]})
    assert runner_for(root, path, client, []).tick()["counts"] == {"error": 1}


def test_lost_screen_post_adopts_matching_job_without_resubmission(tmp_path, monkeypatch):
    root, path = make_repo(tmp_path, [entry("c", non_core_scan={})])
    client = FakeClient({"c": lambda _: (2.0, 50)}, polls=0)
    runner = runner_for(root, path, client, [])
    def lost(items, **kw):
        client.screens.append(items)
        raise TimeoutError("lost response")
    monkeypatch.setattr(client, "screen_submit", lost)
    assert runner.tick()["counts"] == {"screen": 1}
    monkeypatch.setattr(client, "screen_job", lambda code: {"code": code, "id": "a15b6ee924e0", "state": "running", "version": 1})
    assert runner.tick(can_submit=lambda *_: False)["counts"] == {"done": 1}
    assert len(client.screens) == 1


def test_screen_current_record_without_job_id_needs_its_own_proof(tmp_path, monkeypatch):
    root, path = make_repo(tmp_path, [entry("c", non_core_scan={})])
    client = FakeClient({"c": lambda _: (2.0, 50)}, polls=0)
    runner = runner_for(root, path, client, [])
    hashes = {"sheet_sha256": "a" * 64, "code_sha256": "b" * 64}
    st = runner.state["strategies"]["c"]
    st.update(phase="screen", screen={"state": "submitting", "version": 1, **hashes})
    runner._save()
    record = {"code": "c", "version": 1, "state": "done", "id": None, "record_state": "current", "record_version": 1,
              **{"record_" + k: v for k, v in hashes.items()}}
    monkeypatch.setattr(client, "screen_job", lambda _: record)
    assert runner.tick(can_submit=lambda *_: False)["counts"] == {"done": 1}
    assert runner.state["strategies"]["c"]["screen"]["state"] == "recorded" and not client.screens


def test_compact_screen_submission_receipt_uses_same_jobs_detailed_freeze(tmp_path, monkeypatch):
    root, path = make_repo(tmp_path, [entry("c")])
    client = FakeClient({}, polls=0)
    runner = runner_for(root, path, client, [])
    hashes = {"sheet_sha256": "3" * 64, "code_sha256": "4" * 64}
    runner.state["strategies"]["c"].update(phase="screen", screen={"state": "new", "version": 1, **hashes})
    runner._save()
    compact = {"id": "befe00000001", "code": "c", "version": 1, "state": "queued"}
    def submit(items, **kw):
        assert items == [{"code": "c", "version": 1, **hashes}]
        return {"jobs": [compact]}
    details = iter([client.screen_job("c"), {**compact, **hashes}])
    monkeypatch.setattr(client, "screen_job", lambda code: next(details))
    monkeypatch.setattr(client, "screen_submit", submit)
    assert runner.tick()["counts"] == {"done": 1}


def test_real_preflight_binds_original_freeze_and_version(demo_repo):
    directory = demo_repo / "strategies" / "ma_cross_demo"
    current = json.loads((directory / "凍結.json").read_text())["current"]
    hashes = {k: current[k] for k in ("sheet_sha256", "code_sha256")}
    clean = preflight(demo_entry(**hashes), strategies_dir=directory.parent, repo_root=demo_repo)
    assert {k: clean[k] for k in hashes} == hashes
    with pytest.raises(TuneBatchError, match="凍結指紋"):
        preflight(demo_entry(**{**hashes, "code_sha256": "0" * 64}),
                  strategies_dir=directory.parent, repo_root=demo_repo)


def test_initial_retune_checks_scope_but_recovers_completed_freeze_before_new_dispatch(tmp_path, monkeypatch):
    root, path = make_repo(tmp_path, [entry("a")])
    client = FakeClient({"a": plateau_score}, polls=0)
    retunes = []
    runner = runner_for(root, path, client, retunes)
    def held(code, version):
        return runner.state["strategies"][code]["phase"] != "retune"
    assert runner.tick(can_submit=held)["counts"] == {"retune": 1} and not retunes
    # The same registered upgrade completed between the old runner's file commit and its checkpoint.
    monkeypatch.setattr(runner, "_already_retuned", lambda *args: True)
    client.versions["a"] = 2
    assert runner.tick(can_submit=lambda *_: False)["counts"] == {"screen": 1}
    assert runner.state["strategies"]["a"]["retune"]["adopted"] and not retunes and not client.screens
    assert runner.tick(can_submit=lambda code, version: version == 2)["counts"] == {"done": 1}


@pytest.fixture
def rejected_grid(tmp_path, monkeypatch):
    from fx.web.api import ApiError

    hashes = {"sheet_sha256": "a" * 64, "code_sha256": "b" * 64}
    plan = entry("b", core={"fast": [8, 10]}, non_core_scan={}, **hashes)
    root, path = make_repo(tmp_path, [plan])
    client = FakeClient({"b": losing}, polls=0)
    runner = runner_for(root, path, client, [], preflight_fn=lambda e: {
        **hashes, "symbol": "EURUSD", "defaults": {"fast": 10}, "core": e["core"], "non_core_scan": {}})
    def reject(code, body):
        raise ApiError(400, "這個策略沒有參數 slow")
    original_submit = client.optimize_submit
    def fixed_submit(code, body):
        batch_id = original_submit(code, body)["id"]
        batch = client.batches[batch_id]
        batch["mode"] = body["mode"]
        for case in batch["cases"]:
            case["tf"] = "H1"
        return copy.deepcopy(batch)
    original_describe = client.optimize_describe
    monkeypatch.setattr(client, "optimize_describe", lambda code: {
        **original_describe(code), "strategy": code, "version": 1, "tf": "H1",
        "params": [{"name": name, "default": v} for name, v in DEFAULTS[code].items()]})
    monkeypatch.setattr(client, "optimize_submit", reject)
    assert runner.tick()["counts"] == {"error": 1}
    monkeypatch.setattr(client, "optimize_submit", fixed_submit)
    return runner


def recover_grid(runner, **kw):
    return runner.recover_rejected_grid("b", manifest_sha256=runner.sha, reason="修正基準組合的參數解析", **kw)


def test_recovery_preview_and_apply_same_immutable_registration_once(rejected_grid):
    runner = rejected_grid
    client = runner.client
    event_file = runner.state_dir / "events.jsonl"
    original = runner.state_path.read_bytes(), event_file.read_bytes()
    first = copy.deepcopy(runner.state["strategies"]["b"]["grid"])
    assert runner.tick()["counts"] == {"error": 1} and not client.submits
    preview = recover_grid(runner)
    assert not preview["applied"] and preview["adopted_batch_id"] is None
    assert preview["client_ref"] == first["client_ref"] and preview["parameter"] == "slow"
    assert original == (runner.state_path.read_bytes(), event_file.read_bytes())
    with pytest.raises(TuneBatchError, match="完整清單"):
        runner.recover_rejected_grid("b", manifest_sha256=runner.sha[:12], reason="fix", apply=True)
    with (runner.state_dir / "runner.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(TuneBatchError, match="另一個執行器"):
            recover_grid(runner, apply=True)
    audit = recover_grid(runner, apply=True)
    assert audit["applied"] and audit["original_submitted_at"] == first["submitted_at"] and not client.submits
    assert runner.state["strategies"]["b"]["grid"] == first
    assert runner.tick(can_submit=lambda *_: False)["counts"] == {"grid": 1} and not client.submits
    assert runner.tick()["counts"] == {"first_batch_fail": 1}
    assert len(client.submits) == 1 and not client.screens
    payload = client.submits[0][1]
    assert payload["client_ref"] == first["client_ref"] and payload["values"] == first["values"]
    assert (payload["expected_version"], payload["expected_sheet_sha256"], payload["expected_code_sha256"]) == (
        1, audit["sheet_sha256"], audit["code_sha256"])
    assert recover_grid(runner, apply=True) == audit
    assert event_file.read_text().count('"event": "rejected_grid_recovered"') == 1


def test_recovery_adopts_existing_exact_receipt_without_new_post(rejected_grid):
    runner = rejected_grid
    job = runner.state["strategies"]["b"]["grid"]
    prior = runner.client.optimize_submit("b", runner._body("b", 1, job, "local"))
    assert recover_grid(runner)["adopted_batch_id"] == prior["id"]
    assert recover_grid(runner, apply=True)["adopted_batch_id"] == prior["id"]
    assert runner.state["strategies"]["b"]["grid"]["batch_id"] == prior["id"]
    assert runner.tick()["counts"] == {"first_batch_fail": 1}
    assert len(runner.client.submits) == 1 and not runner.client.screens


@pytest.mark.parametrize("fault", ["ref", "values", "phase", "batch_id", "code_hash", "generic_error", "event",
                                   "validation", "holdout", "pending", "screen", "protocol", "second_receipt",
                                   "other_plan", "other_freeze", "other_cases", "first_round_reservations",
                                   "holdout_reservations", "upgrade_intents"])
def test_recovery_refuses_existing_effects_or_changed_registration(rejected_grid, monkeypatch, fault):
    from fx.screen.core import validation_pending_path
    from fx.screen.legacy_history import locations

    runner = rejected_grid
    st = runner.state["strategies"]["b"]
    grid = st["grid"]
    if fault == "ref":
        grid["client_ref"] += "-new"
    elif fault == "values":
        grid["values"] = {"fast": [2, 10]}
    elif fault == "phase":
        st["phase"] = "first_batch_fail"
    elif fault == "batch_id":
        grid["batch_id"] = "123456789012"
    elif fault == "code_hash":
        st["preflight"]["code_sha256"] = "c" * 64
    elif fault == "generic_error":
        st["error"] = "ApiError: 其他故障"
    elif fault == "event":
        runner._event("b", "grid_submitted", batch_id="987654321098")
    elif fault in ("validation", "holdout", "pending"):
        val, hold, *_ = locations(runner.repo_root)
        row = ["date", "b", "v1", "a" * 64, "b" * 64, "EURUSD", "H1", "start", "end", "used"]
        if fault == "pending":
            mark = validation_pending_path(val, "b", row[3], row[4])
            mark.parent.mkdir(parents=True)
            mark.touch()
        else:
            (val if fault == "validation" else hold).write_text("\t".join(row) + "\n")
    elif fault == "screen":
        monkeypatch.setattr(runner.client, "screen_job", lambda c: {
            "code": c, "version": 1, "id": "001122334455", "state": "done", "record_state": "current"})
    elif fault == "protocol":
        monkeypatch.setattr(runner.client, "optimize_describe", lambda c: {"batches": []})
    elif fault in ("first_round_reservations", "holdout_reservations", "upgrade_intents"):
        import sqlite3
        from contextlib import closing
        ledger = locations(runner.repo_root)[3]
        ledger.parent.mkdir(parents=True)
        with closing(sqlite3.connect(ledger)) as db:
            for table in ("first_round_reservations", "holdout_reservations", "upgrade_intents"):
                db.execute(f"CREATE TABLE {table} (version_id TEXT)")
            db.execute(f"INSERT INTO {fault} VALUES (?)", ("b:v2" if fault == "upgrade_intents" else "b:v1",))
            db.commit()
    else:
        body = copy.deepcopy(runner._body("b", 1, grid, "local"))
        if fault == "other_plan":
            body["client_ref"] += "-else"
        if fault == "other_freeze":
            body["expected_sheet_sha256"] = "e" * 64
        if fault == "other_cases":
            body["values"]["fast"] = [10, 11]
        runner.client.optimize_submit("b", body)
        if fault == "second_receipt":
            runner.client.optimize_submit("b", body)
    runner._save()
    event_file = runner.state_dir / "events.jsonl"
    old = runner.state_path.read_bytes(), event_file.read_bytes(), len(runner.client.submits)
    with pytest.raises(TuneBatchError):
        recover_grid(runner, apply=True)
    assert old == (runner.state_path.read_bytes(), event_file.read_bytes(), len(runner.client.submits))
    assert not runner.client.screens


def test_recovery_rechecks_screen_at_capacity_before_dispatch(rejected_grid, monkeypatch):
    runner = rejected_grid
    recover_grid(runner, apply=True)
    assert runner.tick(can_submit=lambda *_: False)["counts"] == {"grid": 1}
    monkeypatch.setattr(runner.client, "screen_job", lambda c: {
        "code": c, "version": 1, "id": "123456789abc", "state": "running", "record_state": "none"})
    assert runner.tick()["counts"] == {"error": 1} and not runner.client.submits
    assert recover_grid(runner, apply=True)["applied"]
    assert runner.tick()["counts"] == {"error": 1}


def test_recovery_replays_only_missing_audit_event_after_checkpoint_save(rejected_grid, monkeypatch):
    runner = rejected_grid
    original_event = runner._event
    def interrupted(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(runner, "_event", interrupted)
    with pytest.raises(OSError):
        recover_grid(runner, apply=True)
    monkeypatch.setattr(runner, "_event", original_event)
    assert recover_grid(runner, apply=True)["applied"]
    assert runner.tick()["counts"] == {"first_batch_fail": 1}
    assert len(runner.client.submits) == 1 and (runner.state_dir / "events.jsonl").read_text().count(
        '"event": "rejected_grid_recovered"') == 1


def test_recovery_does_not_reauthorize_the_same_failed_submission(rejected_grid, monkeypatch):
    from fx.web.api import ApiError
    runner = rejected_grid
    attempts = []
    def same_rejection(code, body):
        attempts.append(body["client_ref"])
        raise ApiError(400, "這個策略沒有參數 slow")
    monkeypatch.setattr(runner.client, "optimize_submit", same_rejection)
    audit = recover_grid(runner, apply=True)
    assert runner.tick()["counts"] == {"error": 1}
    assert recover_grid(runner, apply=True) == audit
    assert runner.tick()["counts"] == {"error": 1} and attempts == [audit["client_ref"]]


# ── 2026-12-06 審查 #4：單一候選暫時失敗不讓整份調優永久終止 ────────────────────────────
def _fail_first_case(client, code_kind, kind=None, times=1):
    """Fail the first non-baseline case of the matching batch on its first `times` completions."""
    original = client.optimize_get
    left = {"n": times}

    def get(code, batch_id):
        batch = original(code, batch_id)
        if batch["client_ref"].endswith(code_kind) and batch["status"] == "done" and left["n"] > 0:
            stored = client.batches[batch_id]
            if not stored.get("_failed_once"):
                stored["_failed_once"] = True
                left["n"] -= 1
                case = next(c for c in stored["cases"] if not c["baseline"])
                case.update(status="failed", message="MemoryError: Windows 記憶體不足", pips=None)
                if kind:
                    case["error_kind"] = kind
                batch = copy.deepcopy(stored)
        return batch
    client.optimize_get = get
    return client


def _requeue(client):
    calls = []

    def retry(code, batch_id, ref):
        calls.append((code, batch_id, ref))
        batch = client.batches[batch_id]
        failed = [c for c in batch["cases"] if c["status"] == "failed"]
        if not failed or any(c.get("error_kind") == "contract" for c in failed):
            return None
        for case in failed:
            case.update(status="queued", message="")
            case.pop("error_kind", None)
        batch.update(status="queued", left=0)
        batch.pop("_failed_once", None)
        return copy.deepcopy(batch)
    client.retry_failed_cases = retry
    return calls


def test_transient_grid_case_failure_is_retried_on_the_same_batch(tmp_path):
    root, path = make_repo(tmp_path, [entry("b")])
    client = _fail_first_case(FakeClient({"b": losing}, polls=0), "grid")
    calls = _requeue(client)
    status = runner_for(root, path, client, []).run(poll_seconds=0)
    assert status["strategies"]["b"]["phase"] == "first_batch_fail"
    assert len(calls) == 1 and len(client.submits) == 1
    grid = json.loads((root / ".cache" / "tb" / "state.json").read_text())["strategies"]["b"]["grid"]
    assert grid["case_retries"] == 1 and grid["state"] == "done"


def test_exhausted_retries_stop_resumably_and_adopt_the_manual_memory_retry(tmp_path):
    root, path = make_repo(tmp_path, [entry("b")])
    client = FakeClient({"b": losing}, polls=0)
    runner = runner_for(root, path, client, [])
    original = client.optimize_get

    def always_fail(code, batch_id):
        batch = original(code, batch_id)
        if batch["status"] == "done" and not client.batches[batch_id].get("retried_by_user"):
            stored = client.batches[batch_id]
            stored["cases"][1].update(status="failed", message="MemoryError: Windows 記憶體不足", pips=None)
            batch = copy.deepcopy(stored)
        return batch
    client.optimize_get = always_fail
    assert runner.tick()["counts"] == {"error": 1}
    st = runner.state["strategies"]["b"]
    assert st["resume"] == {"phase": "grid", "job": "grid"}
    # The operator's "retry memory" button requeues the same optimizer batch.
    batch = client.batches[st["grid"]["batch_id"]]
    batch["retried_by_user"] = True
    batch["cases"][1].update(status="queued")
    batch["status"] = "queued"
    result = runner_for(root, path, client, []).tick()
    assert result["counts"] == {"first_batch_fail": 1} and len(client.submits) == 1


def test_contract_violation_is_not_retried_or_resumed(tmp_path):
    root, path = make_repo(tmp_path, [entry("b")])
    client = _fail_first_case(FakeClient({"b": losing}, polls=0), "grid", kind="contract")
    calls = _requeue(client)
    runner = runner_for(root, path, client, [])
    assert runner.tick()["counts"] == {"error": 1}
    assert not calls and "resume" not in runner.state["strategies"]["b"]


def test_failed_non_core_scan_marks_parameter_unknown_and_still_screens(tmp_path):
    root, path = make_repo(tmp_path, [entry("a")])
    client = _fail_first_case(FakeClient({"a": plateau_score}, polls=0), "scan-rr")
    status = runner_for(root, path, client, []).run(poll_seconds=0)
    row = status["strategies"]["a"]
    assert row["phase"] == "done" and row["expandable_unknown"] == ["rr"]
    assert client.screens == [[{"code": "a", "version": 2}]]


def test_repeatedly_skipped_screen_submission_is_surfaced_as_held(tmp_path):
    from fx.operations import tune_batch

    root, path = make_repo(tmp_path, [entry("c", non_core_scan={})])
    client = FakeClient({"c": lambda _: (2.0, 50)}, polls=0)
    client.screen_rejections.extend({"status": "skipped", "reason": "同版本已在隊列"}
                                    for _ in range(tune_batch.SCREEN_STUCK_ATTEMPTS))
    runner = runner_for(root, path, client, [])
    for _ in range(tune_batch.SCREEN_STUCK_ATTEMPTS):
        runner.tick()
    screen = runner.state["strategies"]["c"]["screen"]
    assert screen["skipped"] == tune_batch.SCREEN_STUCK_ATTEMPTS and "held" not in runner.status()["strategies"]["c"]
    screen["skipped_since"] = "2026-01-01T00:00:00+00:00"
    held = runner.status()["strategies"]["c"]["held"]
    assert "同版本已在隊列" in held and "略過" in held
    runner._save()
    assert runner.tick()["counts"] == {"done": 1}
    assert "skipped" not in runner.state["strategies"]["c"]["screen"]


def test_runner_publishes_owner_note_only_while_holding_the_lock(tmp_path):
    root, path = make_repo(tmp_path, [entry("b")])
    runner = runner_for(root, path, FakeClient({"b": losing}), [])
    owner = runner.state_dir / "runner.owner"
    with runner._runner_lock() as acquired:
        assert acquired and json.loads(owner.read_text())["pid"] > 0
    assert not owner.exists()


# ── 無可調數值參數（空核心）：只跑凍結預設值一次（2026-12-08 裁定） ──────────
def test_manifest_accepts_empty_core_only_without_scans():
    from fx.operations.tune_batch import validate_manifest

    base = {"schema": "tune_batch_manifest_v1", "manifest_id": "fixed"}
    validate_manifest({**base, "strategies": [entry("c", core={}, non_core_scan={}, constraints=[])]})
    validate_manifest({**base, "strategies": [{"code": "c", "version": 1, "core": {}}]})
    with pytest.raises(TuneBatchError, match="固定參數"):
        validate_manifest({**base, "strategies": [entry("c", core={}, non_core_scan={"rr": [1.5, 3.0]})]})
    with pytest.raises(TuneBatchError, match="core"):
        validate_manifest({**base, "strategies": [{"code": "c", "version": 1}]})


def test_real_preflight_accepts_empty_core_and_rejects_scans_without_core(demo_repo):
    info = preflight(demo_entry(core={}, non_core_scan={}, constraints=[]),
                     strategies_dir=demo_repo / "strategies", repo_root=demo_repo)
    assert info["core"] == {} and info["non_core_scan"] == {} and info["defaults"] == {}
    with pytest.raises(TuneBatchError, match="核心為空"):
        preflight(demo_entry(core={}), strategies_dir=demo_repo / "strategies", repo_root=demo_repo)


def test_fixed_parameters_run_baseline_once_and_screen_without_retune(tmp_path):
    root, path = make_repo(tmp_path, [entry("c", core={}, non_core_scan={}, constraints=[])])
    client = FakeClient({"c": lambda p: (1.5, 40)})
    retunes = []
    r = runner_for(root, path, client, retunes)
    status = r.run(poll_seconds=0)
    assert status["strategies"]["c"]["phase"] == "done" and retunes == []
    assert [(code, body["values"], body["client_ref"]) for code, body in client.submits] == [
        ("c", {}, f"tb-{r.sha[:12]}-c-grid")]
    st = r.state["strategies"]["c"]
    assert len(st["grid"]["cases"]) == 1 and st["grid"]["cases"][0]["baseline"]
    assert st["plateau"]["status"] == "selected" and st["plateau"]["params"] == {}
    assert st["plateau"]["centre"]["n_trades"] == 40 and st["plateau"]["rules"]["fixed_baseline"]
    assert st["scans"] == {} and st["expand"]["params"] == []
    assert st["retune"]["skipped"] and "無可調數值參數" in st["retune"]["reason"]
    assert client.screens == [[{"code": "c", "version": 1}]]
    # 續跑冪等：再跑一次不重送調優或送篩
    status = runner_for(root, path, client, retunes).run(poll_seconds=0)
    assert len(client.submits) == 1 and len(client.screens) == 1


@pytest.mark.parametrize("score", [(-0.5, 80), (2.0, 5), (0.0, 80)])
def test_fixed_parameters_unprofitable_baseline_fails_first_batch(tmp_path, score):
    root, path = make_repo(tmp_path, [entry("c", core={}, non_core_scan={}, constraints=[])])
    client = FakeClient({"c": lambda p: score})
    r = runner_for(root, path, client, [])
    status = r.run(poll_seconds=0)
    st = r.state["strategies"]["c"]
    assert status["strategies"]["c"]["phase"] == "first_batch_fail" and client.screens == []
    assert st["plateau"]["status"] == "first_batch_fail" and st["plateau"]["params"] is None
    events = (root / ".cache" / "tb" / "events.jsonl").read_text(encoding="utf-8")
    assert "固定參數基準不合格" in events


def test_fixed_parameters_resume_adopts_submitted_baseline_by_client_ref(tmp_path):
    root, path = make_repo(tmp_path, [entry("c", core={}, non_core_scan={}, constraints=[])])
    client = FakeClient({"c": lambda p: (1.5, 40)}, polls=5)
    r = runner_for(root, path, client, [])
    r.run(poll_seconds=0, once=True)
    state_path = root / ".cache" / "tb" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["strategies"]["c"]["grid"].update(state="submitting")
    del state["strategies"]["c"]["grid"]["batch_id"]
    state_path.write_text(json.dumps(state), encoding="utf-8")
    status = runner_for(root, path, client, []).run(poll_seconds=0)
    assert status["strategies"]["c"]["phase"] == "done" and len(client.submits) == 1
