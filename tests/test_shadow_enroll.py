"""Automatic enrolment of screened strategies into shadow running (temp dirs, fake inventories)."""
from __future__ import annotations

import copy
import json
import signal
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from fx.data import config
from fx.shadow import enroll
from fx.shadow.assignments import read_assignments
from fx.shadow.runner import journal_for, journals
from fx.stratgen.sheet import file_sha256, sheet_sha256

REAL_GATE = enroll.second_round_gate


def _strategy(root: Path, code="alpha", *, version=1, passed=True, record=True, symbol="EURUSD", tweak=""):
    d = root / code
    d.mkdir(parents=True, exist_ok=True)
    sheet = d / "規則單.md"
    sheet.write_text(f"# {code}\n\n## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n| 品種 | {symbol} |\n| 判定週期 | M1 |\n{tweak}")
    code_file = d / "strategy.py"
    code_file.write_text("from fx.backtest import Open\nDEFAULTS = {}\nclass Strategy:\n"
                         f"    def on_bar(self, ctx): return None\n# {tweak}\n")
    cur = {"version": version, "frozen_at": "2024-07-10T09:59:00Z",
           "sheet_sha256": sheet_sha256(sheet), "code_sha256": file_sha256(code_file)}
    (d / "凍結.json").write_text(json.dumps({"code": code, "current": cur}))
    if record:
        (d / "篩選記錄.json").write_text(json.dumps({
            "code": code, "version": version, "sheet_sha256": cur["sheet_sha256"], "code_sha256": cur["code_sha256"],
            "passed": passed, "stopped_at": None if passed else 1, "screened_at": f"2026-11-1{version}T00:00:00+00:00"}))
    return d


def _host(wid, enabled=True):
    return SimpleNamespace(id=wid, enabled=enabled)


HOSTS = {"windows-mt4": _host("windows-mt4"), "windows-office": _host("windows-office")}


def _cfg(**auto):
    cfg = copy.deepcopy(config.settings())
    base = {"enabled": True, "max_pipelines": 12, "sources": {"EURUSD": "demo", "XAUUSD": "demo"},
            "max_per_worker": {"local": 6, "windows-mt4": 4, "windows-office": 2}}
    base.update(auto)
    cfg.setdefault("shadow", {})["auto_enroll"] = base
    cfg["shadow"]["source_digits"] = {}
    return cfg


def _inv(*rows):
    return [dict({"id": wid, "state": state}, **extra) for wid, state, extra in rows]


READY = _inv(("windows-mt4", "ready", {}), ("windows-office", "ready", {"resource_profile": "light"}))  # 辦公室以獨佔（light）回報；倉庫設定 2026-11-22 起改由遠端決定
OFFLINE = _inv(("windows-mt4", "offline", {}), ("windows-office", "offline", {}))


@pytest.fixture(autouse=True)
def _second_round_passed(monkeypatch):
    """這裡的多數測試驗加入流程本身：預設當作第二輪已通過；第二輪前置另有專門測試（見檔尾）。"""
    monkeypatch.setattr(enroll, "second_round_gate", lambda code, version: (True, "第二輪保留段驗證通過"))


@pytest.fixture
def env(tmp_path):
    strategies = tmp_path / "strategies"
    strategies.mkdir()
    root = tmp_path / "shadow"

    def run(cfg=None, inventory=OFFLINE, hosts=HOSTS, bridge_view=None):
        return enroll.scan(root, strategies, cfg or _cfg(), config.symbols(), inventory=inventory, hosts=hosts,
                           bridge_view=bridge_view, screen_lock_dir=None)

    return SimpleNamespace(strategies=strategies, root=root, run=run)


def _pipelines(root):
    return {j.directory.name: j.info()[0] for j in journals(root)}


def _log(root):
    path = root / enroll.LOG_NAME
    return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []


def test_passed_strategy_enrolled_once_and_rescans_idempotent(env):
    _strategy(env.strategies)
    out = env.run()
    pid = enroll.pipeline_id("alpha", 1, "EURUSD")
    assert list(_pipelines(env.root)) == [pid]
    saved = _pipelines(env.root)[pid]
    bt = config.settings()["backtest"]
    assert (saved["strategy"], saved["version"], saved["source"]) == ("alpha", 1, "demo")
    assert saved["initial_balance"] == bt["initial_balance"] and saved["warmup_days"] == bt["warmup_days"]
    assert out["auto"] == [pid] and out["total"]["count"] == 1
    for _ in range(3):
        env.run()
    assert list(_pipelines(env.root)) == [pid]
    events = _log(env.root)
    assert [e["event"] for e in events] == ["enrolled"]
    assert events[0]["pipeline"] == pid and events[0]["worker"] == "local"
    assert "未涵蓋" in events[0]["reason"]


@pytest.mark.parametrize("case, reason", [
    ("not_passed", "未通過篩選"),
    ("v2_pending", "兩輪制第一輪未明確標記合格"),
    ("version", "篩選記錄是 v1"),
    ("fingerprint", "指紋"),
    ("unfrozen", "未凍結"),
    ("mismatch", "不一致"),
])
def test_ineligible_not_enrolled_with_reason(env, case, reason):
    d = _strategy(env.strategies, passed=case != "not_passed")
    rec = json.loads((d / "篩選記錄.json").read_text())
    if case == "version":
        fz = json.loads((d / "凍結.json").read_text())
        fz["current"]["version"] = 2
        (d / "凍結.json").write_text(json.dumps(fz))
    elif case == "fingerprint":
        rec["code_sha256"] = "0" * 64
        (d / "篩選記錄.json").write_text(json.dumps(rec))
    elif case == "unfrozen":
        (d / "凍結.json").unlink()
    elif case == "mismatch":
        (d / "strategy.py").write_text((d / "strategy.py").read_text() + "# edited\n")
    elif case == "v2_pending":
        rec.update(ruleset_id="two_round_v2", rules_hash="a" * 64,
                   first_round_passed=False, candidate_passed=True,
                   correlation={"status": "pending_cohort"})
        (d / "篩選記錄.json").write_text(json.dumps(rec))
    out = env.run()
    assert _pipelines(env.root) == {}
    assert out["skipped"] and reason in out["skipped"][0]["reason"]
    env.run()
    assert [e["event"] for e in _log(env.root)] == ["skipped"]


def test_correlation_dropped_by_current_summary(env):
    d = _strategy(env.strategies)
    _strategy(env.strategies, "beta")
    fz = json.loads((d / "凍結.json").read_text())["current"]
    entry = {"version": 1, "sheet_sha256": fz["sheet_sha256"], "code_sha256": fz["code_sha256"], "passed": True,
             "correlation": {"kept": False, "with": "zeta", "label": "與 zeta 高度相關（0.91），不保留"}}
    (env.strategies / "_篩選總表.json").write_text(json.dumps({"strategies": {"alpha": entry}, "survivors": ["zeta"]}))
    out = env.run()
    assert list(_pipelines(env.root)) == [enroll.pipeline_id("beta", 1, "EURUSD")]
    assert "與 zeta 高度相關" in out["skipped"][0]["reason"]
    # A stale table entry (other version) does not block, and the reason says so.
    entry["version"] = 9
    (env.strategies / "_篩選總表.json").write_text(json.dumps({"strategies": {"alpha": entry}, "survivors": []}))
    env.run()
    assert enroll.pipeline_id("alpha", 1, "EURUSD") in _pipelines(env.root)
    assert any(e["event"] == "enrolled" and e["strategy"] == "alpha" and "未涵蓋" in e["reason"] for e in _log(env.root))


def test_summary_survivor_enrolled(env):
    d = _strategy(env.strategies)
    fz = json.loads((d / "凍結.json").read_text())["current"]
    entry = {"version": 1, "sheet_sha256": fz["sheet_sha256"], "code_sha256": fz["code_sha256"], "passed": True,
             "correlation": {"kept": True}}
    (env.strategies / "_篩選總表.json").write_text(json.dumps({"strategies": {"alpha": entry}, "survivors": ["alpha"]}))
    env.run()
    assert "保留" in _log(env.root)[0]["reason"]


def test_no_source_configured(env):
    _strategy(env.strategies, symbol="XAUUSD")
    out = env.run(_cfg(sources={"EURUSD": "demo"}))
    assert _pipelines(env.root) == {}
    assert "未設定 XAUUSD" in out["pending"][0]["reason"]


def test_live_quote_check_reused(env):
    _strategy(env.strategies)
    out = env.run(bridge_view=lambda: {"sources": [{"id": "demo", "symbols": [{"symbol": "XAUUSD", "last_bar": 1}]}]})
    assert _pipelines(env.root) == {} and "實時行情" in out["pending"][0]["reason"]
    env.run(bridge_view=lambda: {"sources": [{"id": "demo", "symbols": [{"symbol": "EURUSD", "last_bar": 1}]}]})
    assert len(_pipelines(env.root)) == 1


def test_total_cap_pending_then_enrolled_when_capacity_frees(env):
    for code in ("alpha", "beta", "gamma"):
        _strategy(env.strategies, code)
    out = env.run(_cfg(max_pipelines=2))
    assert len(_pipelines(env.root)) == 2
    assert [p["strategy"] for p in out["pending"]] == ["gamma"] and "總管道上限" in out["pending"][0]["reason"]
    out = env.run(_cfg(max_pipelines=2))
    assert len(_pipelines(env.root)) == 2 and [e["event"] for e in _log(env.root)].count("pending") == 1
    env.run(_cfg(max_pipelines=3))
    assert len(_pipelines(env.root)) == 3
    assert _log(env.root)[-1]["event"] == "enrolled" and _log(env.root)[-1]["strategy"] == "gamma"


def test_per_worker_caps_and_placement_preference(env):
    for code in ("a1", "a2", "a3", "a4", "a5"):
        _strategy(env.strategies, code)
    caps = {"local": 1, "windows-mt4": 2, "windows-office": 1}
    out = env.run(_cfg(max_per_worker=caps), inventory=READY)
    workers = read_assignments(env.root)
    assert sorted(workers.values()) == ["windows-mt4", "windows-mt4", "windows-office"]
    assert out["workers"]["local"] == {"count": 1, "cap": 1}
    assert len(_pipelines(env.root)) == 4 and [p["strategy"] for p in out["pending"]] == ["a5"]
    assert "上限" in out["pending"][0]["reason"]
    # Caps are never exceeded; raising one later lets the pending item through.
    # windows-office is a light station (one compute slot): raising its cap does not add room.
    env.run(_cfg(max_per_worker={**caps, "windows-office": 2}), inventory=READY)
    assert sorted(read_assignments(env.root).values()).count("windows-office") == 1
    assert len(_pipelines(env.root)) == 4
    env.run(_cfg(max_per_worker={**caps, "windows-mt4": 3}), inventory=READY)
    assert sorted(read_assignments(env.root).values()).count("windows-mt4") == 3


def test_manual_pipelines_count_against_caps(env):
    from fx.shadow.enroll import register_default

    manual = _strategy(env.strategies, "manual", record=False)
    register_default(env.root, "hand-made", manual, "demo", _cfg(), config.symbols())
    _strategy(env.strategies, "alpha")
    out = env.run(_cfg(max_pipelines=1))
    assert list(_pipelines(env.root)) == ["hand-made"] and "總管道上限" in out["pending"][0]["reason"]


@pytest.mark.parametrize("extra", [{"admission": {"ok": False}}, {"client": {"accepting": False}}])
def test_admission_false_or_paused_workstation_not_used(env, extra):
    _strategy(env.strategies)
    inv = _inv(("windows-mt4", "ready", extra), ("windows-office", "offline", {}))
    env.run(inventory=inv)
    assert read_assignments(env.root) == {} and len(_pipelines(env.root)) == 1


def test_checking_inventory_defers(env):
    _strategy(env.strategies)
    out = env.run(inventory=_inv(("windows-mt4", "checking", {})))
    assert _pipelines(env.root) == {} and "檢查中" in out["pending"][0]["reason"]
    env.run(inventory=READY)
    assert list(read_assignments(env.root).values()) == ["windows-mt4"]


def test_disabled_setting(env):
    _strategy(env.strategies)
    out = env.run(_cfg(enabled=False))
    assert out["enabled"] is False and _pipelines(env.root) == {} and _log(env.root) == []


def test_new_version_gets_second_pipeline_first_untouched(env):
    d = _strategy(env.strategies)
    env.run()
    first = enroll.pipeline_id("alpha", 1, "EURUSD")
    before = (env.root / first / "ledger.sqlite3").read_bytes()
    _strategy(env.strategies, version=2, tweak="| 備註 | v2 |\n")
    env.run()
    second = enroll.pipeline_id("alpha", 2, "EURUSD")
    pipes = _pipelines(env.root)
    assert set(pipes) == {first, second} and pipes[second]["version"] == 2
    assert (env.root / first / "ledger.sqlite3").read_bytes() == before
    rows = enroll.annotate([{"config": c} for c in pipes.values()], env.root, env.strategies)
    by_id = {r["config"]["id"]: r for r in rows}
    assert by_id[first]["newer_version"] == 2 and by_id[second]["newer_version"] is None
    assert by_id[first]["auto"] and by_id[second]["auto"]


def test_existing_manual_pipeline_for_same_version_is_respected(env):
    from fx.shadow.enroll import register_default

    d = _strategy(env.strategies)
    register_default(env.root, "hand-made", d, "demo", _cfg(), config.symbols())
    env.run()
    assert list(_pipelines(env.root)) == ["hand-made"]
    assert _log(env.root)[0]["event"] == "existing"


def test_restart_safety_and_concurrent_scans(env):
    for code in ("alpha", "beta"):
        _strategy(env.strategies, code)
    threads = [threading.Thread(target=env.run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(_pipelines(env.root)) == 2
    assert [e["event"] for e in _log(env.root)].count("enrolled") == 2
    # Lost state file (crash between creating the ledger and recording it): re-adopted, not duplicated.
    (env.root / enroll.STATE_NAME).unlink()
    out = env.run()
    assert len(_pipelines(env.root)) == 2 and len(out["auto"]) == 2
    assert all("補記" in e["reason"] for e in _log(env.root)[2:])


def test_screening_in_progress_is_deferred(env, tmp_path):
    import fcntl
    import hashlib

    _strategy(env.strategies)
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = lock_dir / f"strategy-{hashlib.sha256(b'alpha').hexdigest()}.lock"
    lock.touch()
    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        enroll.scan(env.root, env.strategies, _cfg(), config.symbols(), inventory=OFFLINE, hosts=HOSTS,
                    screen_lock_dir=lock_dir)
        assert _pipelines(env.root) == {}
    enroll.scan(env.root, env.strategies, _cfg(), config.symbols(), inventory=OFFLINE, hosts=HOSTS,
                screen_lock_dir=lock_dir)
    assert len(_pipelines(env.root)) == 1


def test_pipeline_id_deterministic_and_valid():
    from fx.shadow.runner import ID_RE

    long = "yt_" + "x" * 44
    for code in ("alpha", "yt_gmq_gta63d0_c0bf_i01", long):
        a = enroll.pipeline_id(code, 3, "XAUUSD")
        assert a == enroll.pipeline_id(code, 3, "XAUUSD") and ID_RE.fullmatch(a)
    assert enroll.pipeline_id(long, 3, "XAUUSD") != enroll.pipeline_id(long, 4, "XAUUSD")


def test_bad_settings_rejected():
    for bad in ({"enabled": "yes"}, {"max_pipelines": -1}, {"max_per_worker": {"local": 1.5}}, {"sources": ["x"]}):
        with pytest.raises(ValueError):
            enroll.auto_settings({"shadow": {"auto_enroll": bad}})
    assert enroll.auto_settings({})["max_per_worker"] == enroll.DEFAULT_CAPS


def test_runner_picks_up_new_pipeline_without_restart(env, monkeypatch):
    """The long-lived runner re-lists journals every cycle, so a pipeline created mid-run is ticked."""
    from fx.shadow import cli

    seen = []

    class FakePipeline:
        def __init__(self, journal, *a, **k):
            self.host = k.get("host")
            self.name = journal.directory.name

        def tick(self):
            seen.append(self.name)

        def close(self):
            pass

    monkeypatch.setattr(cli, "Pipeline", FakePipeline)
    events = []

    class ControlledEvent:
        def __init__(self):
            self.event = threading.Event()
            self.waits = 0
            events.append(self)

        def is_set(self): return self.event.is_set()
        def set(self): self.event.set()

        def wait(self, _timeout=None):
            self.waits += 1
            if self.waits == 1:
                _strategy(env.strategies)
                env.run()
                return False
            self.event.set()
            return True

    def unexpected_sleep(_timeout):
        raise AssertionError("runner poll must use stop_requested.wait, not time.sleep")

    monkeypatch.setattr(cli, "threading", SimpleNamespace(Event=ControlledEvent))
    monkeypatch.setattr(cli, "time", SimpleNamespace(sleep=unexpected_sleep))
    monkeypatch.setattr(cli.config, "path", lambda _key: env.root.parent / "runs")
    env.root.mkdir(parents=True, exist_ok=True)
    old_term = signal.getsignal(signal.SIGTERM)
    old_int = signal.getsignal(signal.SIGINT)
    cli._run(env.root, None, once=False, poll_seconds=1, closures={}, delay_s=180, hosts=None)
    assert seen == [enroll.pipeline_id("alpha", 1, "EURUSD")]
    assert len(events) == 1 and events[0].waits == 2
    assert signal.getsignal(signal.SIGTERM) is old_term
    assert signal.getsignal(signal.SIGINT) is old_int


def test_runner_restores_signal_handlers_when_poll_wait_is_interrupted(env, monkeypatch):
    from fx.shadow import cli

    class InterruptedEvent:
        def is_set(self): return False
        def set(self): pass
        def wait(self, _timeout=None): raise KeyboardInterrupt

    monkeypatch.setattr(cli, "threading", SimpleNamespace(Event=InterruptedEvent))
    monkeypatch.setattr(cli.config, "path", lambda _key: env.root.parent / "runs")
    monkeypatch.setattr(cli, "journals", lambda _root: [])
    env.root.mkdir(parents=True, exist_ok=True)
    old_term = signal.getsignal(signal.SIGTERM)
    old_int = signal.getsignal(signal.SIGINT)
    with pytest.raises(KeyboardInterrupt):
        cli._run(env.root, None, once=False, poll_seconds=1, closures={}, delay_s=0, hosts=None)
    assert signal.getsignal(signal.SIGTERM) is old_term
    assert signal.getsignal(signal.SIGINT) is old_int


def test_placement_uses_compute_ledger_budgets_and_light_slot(env):
    """Station memory budgets and the light single slot decide placement; no per-worker caps needed."""
    for code in ("b1", "b2", "b3", "b4", "b5"):
        _strategy(env.strategies, code)
    cfg = _cfg(max_per_worker={})
    cfg["compute_pool"] = {"reserve_mib": 0, "cost_mib": {"shadow_pipeline": 500},
                           "hosts": {"local": {"memory_mib": 500}, "windows-mt4": {"memory_mib": 1000}}}
    inv = _inv(("windows-mt4", "ready", {}), ("windows-office", "ready", {"resource_profile": "light"}))
    out = env.run(cfg, inventory=inv)
    assert sorted(read_assignments(env.root).values()) == ["windows-mt4", "windows-mt4", "windows-office"]
    assert len(_pipelines(env.root)) == 4 and out["workers"]["local"] == {"count": 1, "cap": None}
    assert [p["strategy"] for p in out["pending"]] == ["b5"] and "Mac" in out["pending"][0]["reason"]


def test_pipelines_on_offline_station_count_against_the_mac(env):
    """The runner executes a pipeline of a down workstation on the Mac, so the ledger counts it there."""
    _strategy(env.strategies, "c1")
    cfg = _cfg(max_per_worker={})
    cfg["compute_pool"] = {"reserve_mib": 0, "cost_mib": {"shadow_pipeline": 500},
                           "hosts": {"local": {"memory_mib": 500}, "windows-mt4": {"memory_mib": 1000}}}
    env.run(cfg, inventory=_inv(("windows-mt4", "ready", {}), ("windows-office", "offline", {})))
    (pid,) = _pipelines(env.root)
    assert read_assignments(env.root) == {pid: "windows-mt4"}
    _strategy(env.strategies, "c2")
    out = env.run(cfg, inventory=OFFLINE)                  # c1 now runs on the Mac and fills it
    assert [p["strategy"] for p in out["pending"]] == ["c2"]


def test_live_free_memory_limits_one_scan(env):
    """A station reporting little free memory only takes what fits above the floor, within one scan."""
    for code in ("d1", "d2", "d3", "d4", "d5", "d6"):
        _strategy(env.strategies, code)
    cfg = _cfg(max_per_worker={})
    cfg["compute_pool"] = {"reserve_mib": 0, "free_floor_mib": 1536, "cost_mib": {"shadow_pipeline": 400},
                           "hosts": {"local": {"memory_mib": 800}, "windows-mt4": {"memory_mib": 65536}}}
    admission = {"ok": True, "reason": None, "physical_available_bytes": int(3.4 * 1024 ** 3),
                 "required_physical_bytes": 0, "required_commit_bytes": 0}
    inv = _inv(("windows-mt4", "ready", {"admission": admission}), ("windows-office", "offline", {}))
    out = env.run(cfg, inventory=inv)
    assert list(read_assignments(env.root).values()) == ["windows-mt4"] * 4
    assert len(_pipelines(env.root)) == 6 and out["workers"]["local"]["count"] == 2


def test_register_default_picks_spread_floor_by_strategy_symbol(env):
    """Batch 4: settings backtest.spread_floor_pips is applied per symbol, omitted when unset."""
    from fx.shadow.enroll import register_default

    cfg = _cfg()
    cfg["backtest"]["spread_floor_pips"] = {"EURUSD": 0.5}
    eur = _strategy(env.strategies, "eurfloor", record=False, symbol="EURUSD")
    xau = _strategy(env.strategies, "xaufloor", record=False, symbol="XAUUSD")
    eur_saved, _ = register_default(env.root, "eur-floor", eur, "demo", cfg, config.symbols()).info()
    xau_saved, _ = register_default(env.root, "xau-floor", xau, "demo", cfg, config.symbols()).info()
    assert eur_saved["cost"]["spread_floor_pips"] == 0.5
    assert "spread_floor_pips" not in xau_saved["cost"]
    default_saved, _ = register_default(env.root, "eur-default", eur, "demo", _cfg(), config.symbols()).info()
    assert "spread_floor_pips" not in default_saved["cost"]


# ── 2026-12-16：第二輪保留段驗證通過才加入影子 ─────────────────────────────
def test_gate_function_fails_closed_without_records():
    ok, why = REAL_GATE("alpha", 1)                      # conftest 已把第二輪記錄改指空的臨時目錄
    assert ok is False and "第二輪" in why


def _v2_ok(monkeypatch):
    def fake_evaluate(code_dir, symbols, summary):
        rec = json.loads((code_dir / "篩選記錄.json").read_text())
        return {"ok": True, "version": rec["version"], "symbol": "EURUSD", "timeframe": "M1", "note": "候選"}
    monkeypatch.setattr(enroll, "evaluate", fake_evaluate)


def test_v2_candidate_waits_for_second_round_then_enrolls(env, monkeypatch):
    d = _strategy(env.strategies)
    rec = json.loads((d / "篩選記錄.json").read_text())
    rec.update(ruleset_id="two_round_v2", rules_hash="a" * 64, first_round_passed=True)
    (d / "篩選記錄.json").write_text(json.dumps(rec))
    _v2_ok(monkeypatch)
    calls = []
    monkeypatch.setattr(enroll, "second_round_gate",
                        lambda code, version: calls.append((code, version)) or (False, "等第二輪保留段驗證通過才加入影子：進行中"))
    out = env.run()
    assert _pipelines(env.root) == {} and calls == [("alpha", 1)]
    assert out["pending"] and "第二輪" in out["pending"][0]["reason"]
    monkeypatch.setattr(enroll, "second_round_gate", lambda code, version: (True, "通過"))
    env.run()
    assert list(_pipelines(env.root)) == [enroll.pipeline_id("alpha", 1, "EURUSD")]


def test_legacy_pass_is_no_longer_auto_enrolled(env, monkeypatch):
    _strategy(env.strategies)
    monkeypatch.setattr(enroll, "second_round_gate", lambda code, version: (False, "尚未進行"))
    out = env.run()
    assert _pipelines(env.root) == {}
    assert out["skipped"] and "舊制通過" in out["skipped"][0]["reason"]


def test_gate_never_tears_down_existing_pipelines(env, monkeypatch):
    """已在跑的影子（含自動加入的）不因新前置被拆掉或重判。"""
    _strategy(env.strategies)
    env.run()
    pid = enroll.pipeline_id("alpha", 1, "EURUSD")
    before = (env.root / pid / "ledger.sqlite3").read_bytes()
    monkeypatch.setattr(enroll, "second_round_gate", lambda code, version: (False, "尚未進行"))
    env.run()
    assert list(_pipelines(env.root)) == [pid]
    assert (env.root / pid / "ledger.sqlite3").read_bytes() == before
    assert [e["event"] for e in _log(env.root)] == ["enrolled"]
