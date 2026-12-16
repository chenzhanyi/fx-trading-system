"""The screen diagram only projects the current, locally recorded decisions."""
import json

import pytest

from fx.edge import package
from fx.screen.v2_holdout_status import second_round_verdict
from fx.web import live_mounts
from screen_util import make_strategy
from test_console import _screen_record
from test_live_mounts import req, site
from test_v2_holdout_status import audit, event, paths, reserve


@pytest.fixture
def web(site):
    srv = site["srv"]
    ctx = srv.packages.ctx
    ctx.shadow_root = site["tmp"] / "shadows"
    ctx.edge_dir = site["tmp"] / "mirror"
    ctx.packages_dir = site["tmp"] / "packages"
    ctx.remote_factory = lambda _: pytest.fail("a screen read must never contact a workstation")
    ctx.key_file = site["tmp"] / "absent"
    return srv


def candidate(web, code, *, cohort="candidate", passed=True):
    d = make_strategy(web.app.strategies_dir, code)
    _screen_record(d, passed=passed, stopped_at=None if passed else "A1")
    path = d / "篩選記錄.json"
    rec = json.loads(path.read_bytes())
    rec.update(ruleset_id="two_round_v2", cohort={"status": cohort}, first_round_passed=passed)
    path.write_text(json.dumps(rec))
    return d


def view(web):
    status, data = req(web, "GET", "/api/screen/_lifecycle")
    assert status == 200, data
    assert list(s["key"] for s in data["stages"]) == [
        "first", "correlation", "second", "shadow", "mount", "package", "execution"]
    assert all(s["count"] == len(s["rows"]) for s in data["stages"])
    codes = [r["code"] for s in data["stages"] for r in s["rows"]]
    assert len(codes) == len(set(codes)) == data["total"]
    return data, {s["key"]: {r["code"]: r for r in s["rows"]} for s in data["stages"]}


def archive(ctx, d, *, ws="office", mode="paper", status="active", number=19, mismatched=False):
    frozen = json.loads((d / "凍結.json").read_text())["current"]
    pipe = "p-" + d.name
    entry = {**frozen, "strategy_id": d.name + ":v1", "strategy": d.name, "pipeline": pipe, "mode": mode}
    if mismatched:
        entry["sheet_sha256"] = "b" * 64
    local = ctx.packages_dir / ws
    local.mkdir(parents=True)
    raw = json.dumps({"workstation": ws, "version": number, "entries": [entry]}).encode()
    (local / f"pkg-{number}.json").write_bytes(raw)
    (local / f"pkg-{number}.sig").write_bytes(b"fixture")
    receipt = {"kind": "review", "workstation": ws, "version": number, "package_sha256": package.package_sha256(raw)}
    (local / "approvals.jsonl").write_text(json.dumps(receipt) + "\n")
    mirror = ctx.edge_dir / ws / "packages"
    mirror.mkdir(parents=True)
    record = {"status": status, "version": number, "strategy_id": entry["strategy_id"]}
    # A single entry may take effect ahead of the package-level change.
    (mirror / "state.json").write_text(json.dumps({"active_version": number - 1, "entries": {pipe: record}}))


def test_seven_stops_once_per_strategy_including_active_paper_and_exec(web):
    root = web.app.strategies_dir
    make_strategy(root, "draft", frozen=False)
    make_strategy(root, "new")
    candidate(web, "failed", cohort="not_reached", passed=False)
    for state in ("pending_cohort", "redundant", "batch_cancelled"):
        candidate(web, state, cohort=state, passed=False)
    for code in ("holdout", "observe", "no_pipe", "restricted", "approved", "running"):
        candidate(web, code)
    archive(web.packages.ctx, root / "running")
    archive(web.packages.ctx, root / "running", ws="branch", mode="exec")
    archive(web.packages.ctx, root / "approved", ws="stage", status="staged")
    checked = []
    pipes = [{"id": f"p-{code}", "strategy": code, "version": 1}
             for code in ("holdout", "observe", "restricted", "approved", "running")]
    pipes.append({"id": "old", "strategy": "no_pipe", "version": 7})
    web.live_mounts._pipelines = lambda: pipes
    web.live_mounts._judge_kw = {
        "holdout_fn": lambda c, v: {"passed": c != "holdout", "detail": "保留段未過"},
        "shadow_fn": lambda c, v: checked.append(c) or {"passed": c != "observe"}}
    base = web.console._read_strategy

    def read(directory, *args, **kwargs):
        row = base(directory, *args, **kwargs)
        return {**row, "symbol": "UNKNOWN"} if directory.name == "restricted" else row

    web.console._read_strategy = read
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    data, stages = view(web)
    assert data["omitted"] == 1 and data["warnings"] == []
    assert "3 個日曆月" in data["shadow_rule"] and "20 筆" in data["shadow_rule"]
    assert set(stages["first"]) == {"new", "failed"}
    assert set(stages["correlation"]) == {"pending_cohort", "redundant", "batch_cancelled"}
    assert set(stages["second"]) == {"holdout"}
    assert set(stages["shadow"]) == {"observe", "no_pipe"}
    assert set(stages["mount"]) == {"restricted"}
    assert set(stages["package"]) == {"approved"}
    assert "核准及簽名" in stages["package"]["approved"]["detail"]
    assert set(stages["execution"]) == {"running"}
    assert "office（紙上）" in stages["execution"]["running"]["detail"]
    assert "branch（執行）" in stages["execution"]["running"]["detail"]
    assert set(checked) == {"observe", "restricted", "approved", "running"}
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    assert req(web, "POST", "/api/screen/_lifecycle")[0] >= 400


@pytest.mark.parametrize("status,mismatch", [("retiring", False), ("retired", False), ("active", True)])
def test_old_or_retiring_entry_does_not_count_as_execution(web, status, mismatch):
    d = candidate(web, "edge_a")
    web.live_mounts._pipelines = lambda: [{"id": "p-edge_a", "strategy": "edge_a", "version": 1}]
    web.live_mounts._judge_kw = dict.fromkeys(["holdout_fn", "shadow_fn"], lambda *_: {"passed": True})
    archive(web.packages.ctx, d, status=status, mismatched=mismatch)
    _, stages = view(web)
    assert "edge_a" in stages["package"] and not stages["execution"]


def test_current_holdout_verdict_precedes_existing_shadow_and_stale_screen_is_not_counted(web, paths, monkeypatch):
    ledger, log, settings = paths
    d = candidate(web, "strat_a")
    reserve(ledger, "strat_a:v1", "consumed")
    web.live_mounts._pipelines = lambda: [{"id": "old", "strategy": "strat_a", "version": 1}]
    web.live_mounts._judge_kw = {"holdout_fn": lambda c, v: second_round_verdict(c, v, settings=settings)}
    monkeypatch.setattr(live_mounts, "shadow_ready", lambda *_: pytest.fail("shadow before holdout"))
    assert "strat_a" in view(web)[1]["second"]
    assert not log.exists()
    audit(log, event("complete", holdout={"passed": True}))
    monkeypatch.setattr(live_mounts, "shadow_ready", lambda *_: {"passed": False, "detail": "未滿三個月"})
    before = (ledger.read_bytes(), log.read_bytes())
    assert view(web)[1]["shadow"]["strat_a"]["detail"].endswith("未滿三個月")
    _screen_record(d, passed=True, version=9)
    assert "strat_a" in view(web)[1]["first"]
    assert (ledger.read_bytes(), log.read_bytes()) == before


def test_empty_screen_has_seven_zeros_and_does_not_read_later_stages(web):
    web.live_mounts._pipelines = lambda: pytest.fail("empty screen must not inspect journals")
    data, stages = view(web)
    assert data["total"] == data["omitted"] == 0 and not any(stages.values())


def test_mirror_and_signed_file_must_refer_to_the_same_workstation_and_approval(web):
    d = candidate(web, "edge_a")
    web.live_mounts._pipelines = lambda: [{"id": "p-edge_a", "strategy": "edge_a", "version": 1}]
    web.live_mounts._judge_kw = dict.fromkeys(["holdout_fn", "shadow_fn"], lambda *_: {"passed": True})
    ctx = web.packages.ctx
    archive(ctx, d)
    path = ctx.edge_dir / "office/packages/state.json"
    original = json.loads(path.read_bytes())
    path.write_text(json.dumps({**original, "workstation": "other"}))
    data, stages = view(web)
    assert data["warnings"] and "edge_a" in stages["package"] and not stages["execution"]
    path.write_text(json.dumps(original))
    manifest = ctx.packages_dir / "office/pkg-19.json"
    manifest.write_bytes(manifest.read_bytes() + b" ")
    data, stages = view(web)
    assert data["warnings"] and "edge_a" in stages["package"] and not stages["execution"]
