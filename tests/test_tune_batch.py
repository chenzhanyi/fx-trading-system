"""B 類調優批次執行器：清單不可變、預檢、輪流分派與併發上限、高原→掃描→標記→升版→送篩、續跑與暫停。"""
import copy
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
                             "left": self.polls}
        self.submits.append((code, copy.deepcopy(body)))
        self.inflight_max = max(self.inflight_max, self._inflight())
        return {"id": bid}

    def optimize_describe(self, code):
        return {"batches": [{"id": b["id"], "client_ref": b["client_ref"]} for b in self.batches.values()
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
        return {"jobs": [{"id": f"s{len(self.screens):011d}", "state": "queued", "version": items[0]["version"]}],
                "rejected": []}

    def screen_job(self, code):
        return {"id": None, "version": None}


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


def test_workers_override_changes_only_where_jobs_run(tmp_path):
    root, path = make_repo(tmp_path, [entry("a"), entry("b")], max_concurrent=1)
    client = FakeClient({"a": losing, "b": losing})
    r = runner_for(root, path, client, [])
    r.workers = ["local"]
    r.run(poll_seconds=0)
    assert {body["worker"] for _, body in client.submits} == {None}
