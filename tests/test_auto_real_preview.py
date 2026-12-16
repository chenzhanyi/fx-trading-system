"""Daily promotion preview on generated prices, frozen fixture strategies and local mirror files only."""
import ast
from copy import deepcopy
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import yaml

from fx.edge import package as pk
from fx.live import auto_preview as preview
from fx.live import preview_draft as drafts
from fx.live import preview_evidence as evidence
from fx.live.preview_metrics import correlations, shadow_equity
from fx.screen.v2_lineage import LineageLedger
from fx.shadow.journal import Journal
from fx.shadow.runner import _new_execution
from fx.stratgen.freeze import deps_sha256
from fx.stratgen.sheet import file_sha256, sheet_sha256
from fx.web.server import Handler, TOKEN_HEADER

PROJECT = Path(__file__).resolve().parents[1]
WS, SERVER, LOGIN = "test-office", "Synthetic-Real", 1234
SPEC = {"digits": 5, "pip_size": 0.0001, "contract_size": 100000, "pip_value_usd": 10.0,
        "quote_currency": "USD", "min_lot": 0.01, "lot_step": 0.01,
        "session": {"week_open": "Mon 10:00", "week_close": "Mon 10:05", "daily_break": None}}
HISTORY = pd.date_range("2020-01-06 10:00", periods=66, freq="W-MON", tz="America/New_York")
START = HISTORY[0].tz_convert("UTC")
CUTOFF = HISTORY[-1].tz_convert("UTC").normalize() + pd.Timedelta(days=1)


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def policy():
    return preview.load_policy(PROJECT / "config/auto_real_preview.yaml")


def test_shadow_curve_partial_profit_floating_loss_and_open_short():
    times = pd.date_range("2020-01-06T15:00:00Z", periods=5, freq="min")
    market = pd.DataFrame({"time": times, "bid_close": [100., 95, 101, 103, 100], "ask_close": [101., 96, 102, 104, 101]})
    cfg = {"start": times[0], "cost": {"mode": "data", "slippage_pips": 0.0}, "initial_balance": 1000,
           "spec": {**SPEC, "pip_size": 1, "contract_size": 10, "pip_value_usd": 10}, "simulated": False}
    part = {"time": times[2], "lots": 1, "lots_after": 1, "pnl_usd": 9, "cost_usd": 1}
    t = {"trade_id": 1, "direction": "long", "entry_time": times[0], "entry_price": 100., "lots": 2.,
         "exit_time": times[3], "pnl_usd": 38., "cost_usd": 2., "partial_exits": [part]}
    short = {"trade_id": 2, "direction": "short", "entry_time": times[4], "entry_price": 102, "lots": 1}
    end = times[-1] + pd.Timedelta(minutes=1)
    snap = {"config": cfg, "market": market, "trades": [t],
            "status": {"as_of": end, "execution": {"position": short, "n_closed": 1, "equity": 1048., "balance": 1038.}}}
    m = shadow_equity(snap, end)
    assert m["curve"].equity.tolist() == [1000., 900., 1019., 1038., 1048.]
    assert m["drawdown_pct"] == 10 and (m["closed"], m["net_usd"]) == (1, 38)
    assert not m["daily"]
    for modify in (
        lambda s: s["config"]["cost"].pop("slippage_pips"), lambda s: s["trades"][0].pop("cost_usd"),
        lambda s: s.update(market=s["market"].drop(index=1)),
        lambda s: s["trades"][0].update(entry_time=times[0] - pd.Timedelta(minutes=1)),
        lambda s: s["status"]["execution"].update(balance=1047)):
        broken = deepcopy(snap)
        modify(broken)
        with pytest.raises((ValueError, KeyError)):
            shadow_equity(broken, end)


def test_correlations_latest_common_dates_exposure_and_actual_portfolio():
    dates = pd.date_range("2018-01-01", periods=70, freq="B").strftime("%Y-%m-%d")
    def series(v):
        return {d: {"return": x, "exposed": True} for d, x in zip(dates, v)}
    rng = np.random.default_rng(101)
    c, p, q = [series(rng.normal(0, .01, len(dates))) for _ in range(3)]
    # 缺少首尾不同日期：只用最近 60 個共同交易日，不補零。實盤組合與候選完全同向。
    p.pop(dates[-1])
    q.pop(dates[0])
    kws = {"days": 60, "exposure_days": 20}
    members, weights = {"p": p, "q": q}, {"p": 3, "q": 1}
    sh = correlations(c, members, weights, **kws)
    assert (sh["start"], sh["end"]) == (dates[9], dates[-2])
    assert sh["portfolio"] < .4 and max(sh["members"].values()) < .6
    observed = correlations(c, members, weights, actual={"portfolio": c, "members": {"p": c, "q": q}}, **kws)
    assert observed["portfolio"] == pytest.approx(1) and observed["members"]["p"] == pytest.approx(1)
    for bad_members, bad_weights in (({}, {}), ({"p": p}, {}), ({"p": series([1.] * 70)}, {"p": 1}),
             ({"p": dict(list(p.items())[:59])}, {"p": 1}),
             ({"p": {d: {"return": 0., "exposed": False} for d in dates}}, {"p": 1})):
        with pytest.raises(ValueError):
            correlations(c, bad_members, bad_weights, **kws)


def native_journal(root, code, daily_moves):
    directory = root / "strategies" / code
    directory.mkdir(parents=True)
    sheet = directory / "規則單.md"
    sheet.write_text(f"# {code}\n\n## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n| 品種 | EURUSD |\n| 判定週期 | M1 |\n")
    strategy = directory / "strategy.py"
    strategy.write_text(
        'from fx.backtest import Open, Close\nDEFAULTS = {}\nclass Strategy:\n'
        '    def __init__(self):\n        self.count = 0\n'
        '    def on_bar(self, ctx):\n        self.count += 1\n'
        '        if self.count % 5 == 1:\n            return Open("long", stop=1.0)\n'
        '        if self.count % 5 == 2:\n            return Close("flat")\n')
    deps = deps_sha256()
    frozen = {"version": 1, "deps": deps, "code_sha256": file_sha256(strategy), "sheet_sha256": sheet_sha256(sheet)}
    write(directory / "凍結.json", {"current": frozen})
    first = {"version": 1, "code": code, "ruleset_id": "two_round_v2", "passed": True, "first_round_passed": True,
             "screened_at": "2019-12-01T00:00:00Z", "lineage": {"family_id": code}, "rules_hash": "a"*64,
             "symbol": "EURUSD", "timeframe": "M1", "sheet_sha256": frozen["sheet_sha256"], "code_sha256": frozen["code_sha256"],
             "round1": {"symbol_spec": SPEC, "expectancy_lots": 0.01, "iid_lower_bound": .7,
                        "moving_block_lower_bound": .6, "lower_bound": .6}}
    write(directory / "篩選記錄.json", first)
    cfg = {"id": code, "strategy": code, "source": "synthetic", "start": START.isoformat(), "symbol": "EURUSD",
           "version": 1, "timeframe": "M1", "code_sha256": frozen["code_sha256"], "sheet_sha256": frozen["sheet_sha256"],
           "deps_sha256": deps["combined"], "cost": {"mode": "data", "slippage_pips": 0},
           "sizing": {"mode": "fixed", "lots": .01}, "spec": SPEC, "simulated": False, "initial_balance": 10000}
    j = Journal(root / "data" / "shadow" / code)
    j.create(cfg, strategy.read_bytes())
    times = [t.tz_convert("UTC") + pd.Timedelta(minutes=i) for t in HISTORY for i in range(5)]
    # 每週 5 根都是這個合成券商的完整交易時段。每週一筆，兩條管道的盈虧獨立。
    frame = pd.DataFrame({"time": times, "recv_time": [t + pd.Timedelta(minutes=1) for t in times],
                          "source": "synthetic", "backfill": False, "volume": 1.})
    frame["time"] = frame["time"].dt.as_unit("ns")
    frame["recv_time"] = frame["recv_time"].dt.as_unit("ns")
    for side, offset in (("bid", 0.), ("ask", .00002)):
        for key in ("open", "high", "low", "close"):
            frame[f"{side}_{key}"] = [1.1 + offset + (daily_moves[day] if i >= 2 else 0) for day in range(len(HISTORY)) for i in range(5)]
    execution = _new_execution(j, cfg)
    execution.advance(frame)
    ledgers = execution.ledgers()
    j.commit(frame, {"state": "current", "as_of": times[-1] + pd.Timedelta(minutes=1), "execution": execution.snapshot()},
             ledgers, {k: 0 for k in ledgers})
    assert len(ledgers["trades"]) == len(HISTORY)
    return cfg, first


def seed_holdout(root, code, settings):
    path, audit = (Path(settings["screen_v2"][k]) for k in ("family_ledger", "second_round_audit"))
    LineageLedger(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO families(symbol,family_id,classification,source_evidence,source_hash,n) VALUES(?,?,?,?,?,?)",
                   ("EURUSD", code, "A", "{}", "h", 1))
        db.execute("INSERT INTO versions(symbol,family_id,version_id,sequence,strategy_code,freeze_fingerprints,source_evidence)"
                   " VALUES(?,?,?,?,?,?,?)", ("EURUSD", code, f"{code}:v1", 1, code, "{}", "{}"))
        db.execute("INSERT INTO holdout_reservations(reservation_id,symbol,family_id,version_id,request_id,start_utc,"
                   "end_exclusive_utc,ruleset_id,rules_hash,status) VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (code, "EURUSD", code, f"{code}:v1", "test-"+code, "2019-11-01", "2019-12-01", "two_round_v2", "a"*64, "consumed"))
    bootstrap = {"confidence": .95, "replicates": 10000, "seed": 20261118, "iid_lower_bound": .8,
                 "moving_block_lower_bound": .9, "lower_bound": .8, "sample_sha256": "c"*64, "n_trades": 66, "block_length": 5,
                 "order": "close_time_then_entry_time_then_stable_trade_id", "interval": "entry_inclusive_exit_exclusive",
                 "block_sampling": "circular_contiguous_close_order_blocks_truncated_at_n"}
    event = {"event": "complete", "reservation_id": code, "family_id": code, "symbol": "EURUSD", "version_id": f"{code}:v1",
             "rules_hash": "a"*64, "completed_at": "2019-12-30T00:00:00Z",
             "holdout": {"passed": True, "n_trades": 66, "expectancy_pips": 2.0, "bootstrap": bootstrap}}
    with audit.open("a") as f:
        f.write(json.dumps(event) + "\n")
    return event


def entry(cfg, magic, mode):
    return {"pipeline": cfg["id"], "strategy": cfg["strategy"], "strategy_id": cfg["strategy"] + ":v1", "version": 1,
            "symbol": "EURUSD", "timeframe": "M1", "code_sha256": cfg["code_sha256"], "sheet_sha256": cfg["sheet_sha256"],
            "sizing": "risk", "base_lots": .01, "max_lots": None, "priority": 100, "max_drawdown_pct": None,
            "magic": magic, "eligibility": {key: True for key in pk.ELIGIBILITY_KEYS}, "mode": mode, "special": None}


def package_fixture(root, configs):
    items = [entry(cfg, i + 20000, "paper" if i == 0 else "exec") for i, cfg in enumerate(configs)]
    base = pk.build_manifest(workstation=WS, account="synthetic-real", version=1, prev_version=0,
        engine_deps_sha256=configs[0]["deps_sha256"], approval={"kind": "review", "by": "tester", "at": START.isoformat(), "note": None},
        risk={"max_open_risk_pct": 1}, entries=items, created_at=START.isoformat())
    raw = pk.canonical(base)
    fingerprint = pk.package_sha256(raw)
    local, edge = root/"data/packages"/WS, root/"data/edge"/WS
    local.mkdir(parents=True)
    (local/"pkg-1.json").write_bytes(raw)
    write(edge/"packages/state.json", {"workstation": WS, "active_version": 1, "staged_version": None,
          "updated_at": START.isoformat(), "entries": {i["pipeline"]: {"status": "active", "strategy_id": i["strategy_id"],
                                                                         "magic": i["magic"]} for i in items}})
    write(edge/"packages/events.jsonl", {"event": "active", "workstation": WS, "at": START.isoformat(),
                                        "version": 1, "package_sha256": fingerprint})
    acct = {"workstation": WS, "login": LOGIN, "server": SERVER}
    summary = {**acct, "seq": 20, "at": CUTOFF.isoformat(), "current": True, "currency": "USD", "trade_mode": "real",
               "ea": {"last_book_at": CUTOFF.isoformat()}, "send_state": "real_unarmed",
               "foreign_tickets": 0, "commands": {"active": 0}, "positions": [],
               "strategies": {e["strategy_id"]: {k: e[k] for k in ("mode", "pipeline", "magic")} for e in items}}
    write(edge/"gateway/accounts"/f"{LOGIN}.json", summary)
    write(edge/"gateway/latest.json", summary)
    write(edge/"gateway/events.jsonl", {"login": LOGIN, "workstation": WS, "seq": 19, "received_at": CUTOFF.isoformat(),
                                       "kind": "gateway_start", "id": 1, "data": {"account": {"server": SERVER, "login": LOGIN}}})
    return base, fingerprint, acct


@pytest.fixture(scope="module")
def offline_project(tmp_path_factory):
    root = tmp_path_factory.mktemp("preview")
    (root/"config").mkdir()
    shutil.copyfile(PROJECT/"config/screen_v2.yaml", root/"config/screen_v2.yaml")
    (root/"config/live_routing.yaml").write_text(yaml.safe_dump({"symbol_map": {"EURUSD": "EURUSD"}}))
    rng = np.random.default_rng(73)
    moves = [(.0003 + rng.uniform(-.00015, .00015, len(HISTORY))) for _ in range(2)]
    configs = [native_journal(root, c, m)[0] for c, m in zip(("candidate", "member"), moves)]
    write(root/"data/shadow/_edge.json", {cfg["id"]: {"host": WS, "phase": "edge", "since": START.isoformat()} for cfg in configs})
    settings = {"data_dir": "data", "screen_v2": {"family_ledger": str(root/"family.sqlite3"), "second_round_audit": str(root/"audit.jsonl")}}
    for c in configs:
        seed_holdout(root, c["id"], settings)
    base, fingerprint, acct = package_fixture(root, configs)
    pol = policy()
    pol["accounts"] = [{**acct, "strategies": ["candidate:v1"], "risk_weights": {"member:v1": 1.},
        "allocations": {"stages": {"member:v1": "manual"}, "last_addition": None,
                        "base_sha256": fingerprint, "as_of": START.isoformat()}}]
    (root/"config/auto_real_preview.yaml").write_text(yaml.safe_dump(pol, allow_unicode=True))
    return root, settings, configs, pol, base, fingerprint, acct


def test_production_daily_evaluation_uses_only_recorded_evidence_and_never_signs(offline_project, monkeypatch):
    root, settings, _cfg, pol, base, fingerprint, _acct = offline_project
    monkeypatch.setenv("FX_SHADOW_DIR", str(root/"data/shadow"))
    monkeypatch.setenv("FX_EDGE_PULL_DIR", str(root/"data/edge"))
    monkeypatch.setenv("FX_PACKAGES_DIR", str(root/"data/packages"))
    from fx.edge import ed25519
    from fx.live.package_cmd import Desk
    from fx.screen import v2_second_round
    def forbidden(*args, **kwargs):
        pytest.fail("唯讀評估觸及保留段、簽名或推送")
    for module, name in ((ed25519, "sign"), (Desk, "approve"), (Desk, "push"), (v2_second_round, "_production_holdout_provider")):
        monkeypatch.setattr(module, name, forbidden)
    existing = {p: p.read_bytes() for p in (root/"data").rglob("*") if p.is_file()}
    report = preview.run_due(root, settings, now=CUTOFF)
    assert report["attempt"] == 1 and not report["errors"]
    row = next(r for r in report["candidates"] if r["pipeline"] == "candidate")
    assert row["passed"], [c for c in row["checks"] if not c["passed"]]
    assert row["draft"]["base_sha256"] == fingerprint and len(row["draft"]["changes"]) == 3
    assert set(row["evidence"]["members"]) == {"member:v1"}
    assert all(c["source"] and c["threshold"] is not None for c in row["checks"])
    assert row["evidence"]["audit_sha256"] and row["evidence"]["shadow_sha256"] and row["evidence"]["risk_sha256"]
    assert preview.latest_report(root/"data") == report
    assert preview.run_due(root, settings, now=CUTOFF + pd.Timedelta(minutes=1)) == report
    assert all(path.read_bytes() == content for path, content in existing.items())
    assert set(p for p in (root/"data").rglob("*") if p.is_file() and preview.REPORT_DIR not in p.parts) == set(existing)


def test_each_missing_or_borderline_statistic_blocks_independently(offline_project, monkeypatch):
    root, settings, configs, pol, base, sha, acct = offline_project
    cfg = configs[0]
    sh = {"cfg": {**cfg, "start": (CUTOFF - pd.Timedelta(days=120)).isoformat()}, "as_of": CUTOFF.isoformat(),
          "reconciled": True, "snapshot_sha256": "f"*64, "metrics": {"closed": 60, "net_usd": 60*.1, "drawdown_pct": 3.}}
    # 首輪基準每筆 0.01 手，每點 0.10 美元；影子恰好 1.0 點，第二輪均值為 2.0。
    def assess():
        rows, _ = evidence.candidate_checks(sh, root, settings, pol, {"minimum_calendar_months": 3, "minimum_closed_trades": 20},
                                            {"EURUSD"}, CUTOFF)
        return {r["key"]: r for r in rows}
    rows = assess()
    assert all(c["passed"] for c in rows.values()), [r for r in rows.values() if not r["passed"]]
    sh["metrics"]["net_usd"] = 60*.095
    assert not assess()["expectancy"]["passed"]
    sh["metrics"].update(closed=59, drawdown_pct=3.0001)
    sh["cfg"]["start"] = (CUTOFF - pd.Timedelta(days=119)).isoformat()
    assert all(not assess()[key]["passed"] for key in ("closed", "shadow_days", "drawdown"))
    sh["reconciled"] = False
    assert not assess()["shadow"]["passed"] and not assess()["drawdown"]["passed"]
    original = evidence._terminal_event
    for change in (lambda h: h.pop("bootstrap"), lambda h: h["bootstrap"].update(seed=0),
                   lambda h: h["bootstrap"].update(lower_bound=0, iid_lower_bound=0),
                   lambda h: h["bootstrap"].update(lower_bound=-.1, moving_block_lower_bound=-.1),
                   lambda h: h["bootstrap"].update(block_length=1),
                   lambda h: h["bootstrap"].update(sample_sha256="invalid")):
        def patch(path, rid):
            ev = deepcopy(original(path, rid))
            change(ev["holdout"])
            return ev
        monkeypatch.setattr(evidence, "_terminal_event", patch)
        assert not assess()["second_floor"]["passed"]


@pytest.mark.parametrize("change", ["magic", "mode", "priority", "order", "risk", "retiring", "target_magic", "other_field"])
def test_draft_rejects_any_unapproved_change(offline_project, change):
    base = offline_project[4]
    v = deepcopy(base)
    if change == "order":
        v["entries"].reverse()
    elif change == "retiring":
        v["retiring"].append({"pipeline": "other"})
    elif change == "risk":
        v["risk"]["max_open_risk_pct"] += .01
    else:
        e = v["entries"][0 if change == "target_magic" else 1]
        if change == "other_field":
            e["spurious"] = True
        elif change == "mode":
            e["mode"] = "paper"
        else:
            key = "magic" if change == "target_magic" else change
            e[key] += 1
    with pytest.raises(ValueError):
        drafts.verify_diff(base, v, "candidate")


@pytest.mark.parametrize("duplicate", ["strategy_id", "magic"])
def test_new_trial_cannot_duplicate_another_entry(offline_project, duplicate):
    _r, _s, configs, _p, base, fingerprint, _a = offline_project
    candidate = {**configs[0], "id": "second-copy"}
    entry = {**base["entries"][0], "pipeline": candidate["id"], "magic": 20330001}
    if duplicate == "magic":
        entry["magic"] = base["entries"][1]["magic"]
    with pytest.raises(ValueError, match="下單編號" if duplicate == "magic" else "同版策略"):
        drafts.trial_draft(base, fingerprint, candidate, server=SERVER, login=LOGIN,
                           lots=.01, risk_pct=.1, new_entry=entry)


@pytest.mark.parametrize("fault", ["missing", "stale", "future", "no_book", "no_state"])
def test_new_summary_cannot_refresh_old_broker_evidence(offline_project, tmp_path, fault):
    root, _, _, _, base, _, account = offline_project
    edge = tmp_path / "edge"
    shutil.copytree(root / "data/edge", edge)
    gateway = edge / WS / "gateway"
    summary = json.loads((gateway / "latest.json").read_text())
    if fault == "missing":
        del summary["ea"]
    elif fault in ("future", "stale"):
        delta = pd.Timedelta(seconds=1 if fault == "future" else -91)
        summary["ea"]["last_book_at"] = (CUTOFF + delta).isoformat()
    elif fault == "no_book":
        summary["send_state"] = "no_book"
    else:
        del summary["send_state"]
    write(gateway / "latest.json", summary)
    write(gateway / "accounts" / f"{LOGIN}.json", summary)
    with pytest.raises(ValueError, match="券商快照"):
        evidence.account_members(edge, account, base, {}, CUTOFF, 90)


def test_second_round_cannot_backfill_a_different_terminal_receipt(offline_project, tmp_path):
    root, settings, _, pol, _, _, _ = offline_project
    original = Path(settings["screen_v2"]["second_round_audit"])
    audit = tmp_path / "second.jsonl"
    settings = deepcopy(settings)
    settings["screen_v2"]["second_round_audit"] = str(audit)
    full = evidence._terminal_event(original, "candidate")
    short = deepcopy(full)
    del short["holdout"]["bootstrap"]
    first = evidence.read_record(root / "strategies/candidate")
    def assess():
        return evidence.audited_holdout("candidate", 1, settings, first, CUTOFF, pol)
    audit.write_text(json.dumps(full) + "\n" + json.dumps(full) + "\n")
    assert assess()["lower"] == .8
    audit.write_text(json.dumps(short) + "\n" + json.dumps(full) + "\n")
    with pytest.raises(ValueError, match="終局"):
        assess()


def test_retiring_member_needs_confirmed_pre_retirement_fingerprint(offline_project, tmp_path):
    root, _, configs, pol, base, _, account = offline_project
    packages, edge = tmp_path / "packages", tmp_path / "edge"
    shutil.copytree(root / "data/packages", packages)
    shutil.copytree(root / "data/edge", edge)
    package = deepcopy(base)
    peer = package["entries"].pop()
    sid, pipe = peer["strategy_id"], peer["pipeline"]
    package.update(version=2, prev_version=1,
                   retiring=[{k: peer[k] for k in ("strategy_id", "pipeline", "magic")} | {"since_version": 2}])
    raw = pk.canonical(package)
    (packages / WS / "pkg-2.json").write_bytes(raw)
    fingerprint = pk.package_sha256(raw)
    with (edge / WS / "packages/events.jsonl").open("a") as stream:
        stream.write("\n" + json.dumps({"event": "active", "workstation": WS, "at": CUTOFF.isoformat(),
                                          "version": 2, "package_sha256": fingerprint}) + "\n")
    shadow = {"cfg": dict(configs[1]), "reconciled": True, "workstation": WS, "daily": []}
    def compare():
        return preview._compare_account(account, package, fingerprint, {sid: pipe}, {}, CUTOFF, pol,
                                        {pipe: shadow}, {"cfg": configs[0], "reconciled": False},
                                        packages=packages, edge=edge)
    assert compare() is None
    shadow["cfg"]["code_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="指紋"):
        compare()
    shadow["cfg"] = configs[1]
    (packages / WS / "pkg-1.json").unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        compare()


def test_trial_preserves_stricter_existing_cap_and_binding(offline_project):
    _r, _s, configs, _p, base, _sha, _a = offline_project
    b = deepcopy(base)
    b["entries"][0].update(entry_cap={"max_lots": .005, "max_risk_pct": .05}, account_binding={"server": SERVER, "logins": [LOGIN]})
    before = deepcopy(b)
    report = drafts.trial_draft(b, drafts.digest(b), configs[0], server=SERVER, login=LOGIN, lots=.01, risk_pct=.1)
    assert b == before and [c["field"] for c in report["changes"]] == ["candidate.mode"]
    with pytest.raises(ValueError, match="帳戶綁定"):
        drafts.trial_draft(b, drafts.digest(b), configs[0], server=SERVER, login=LOGIN+1, lots=.01, risk_pct=.1)


def test_draft_conflicts_and_manual_priority(offline_project, tmp_path):
    root, _settings, _cfg, _pol, _base, fingerprint, _acc = offline_project
    local, edge = tmp_path/"packages", tmp_path/"edge"
    shutil.copytree(root/"data/packages", local)
    shutil.copytree(root/"data/edge", edge)
    def baseline():
        return drafts.active_baseline(local, edge, WS, CUTOFF)
    assert baseline()[2] == fingerprint
    path = local/WS/"drafts/manual.json"
    write(path, {"approved": None})
    with pytest.raises(ValueError, match="人工"):
        baseline()
    path.unlink()
    path = edge/WS/"packages/state.json"
    st = json.loads(path.read_bytes())
    write(path, {**st, "staged_version": 2})
    with pytest.raises(ValueError, match="待生效"):
        baseline()
    write(path, st)
    path = local/WS/"pkg-1.json"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="指紋"):
        baseline()


def test_missing_evidence_retry_day_rollover_and_readonly_http(tmp_path, monkeypatch):
    (tmp_path/"config").mkdir()
    shutil.copyfile(PROJECT/"config/auto_real_preview.yaml", tmp_path/"config/auto_real_preview.yaml")
    calls = []
    def collect(root, settings, pol, cutoff):
        calls.append(cutoff)
        return {"slot": cutoff.date().isoformat(), "cutoff": cutoff.isoformat(), "mode": "preview_only",
                "candidates": [], "errors": ["待補"], "policy_sha256": drafts.digest(pol)}
    monkeypatch.setattr(preview, "evaluate", collect)
    settings = {"data_dir": "temp-data"}
    for offset in (0, 0, 10, 30, 31, 1440):
        preview.run_due(tmp_path, settings, now=CUTOFF + pd.Timedelta(minutes=offset))
    assert len(calls) == 3
    day = tmp_path/"temp-data"/preview.REPORT_DIR/(CUTOFF.date().isoformat()+".json")
    assert json.loads(day.read_bytes())["attempt"] == 2
    req = Handler.__new__(Handler)
    req.server = SimpleNamespace(app=SimpleNamespace(data_dir=tmp_path/"temp-data"), token="fixture")
    req.path, req.headers = "/api/diag/auto-real-preview", {"Host": "127.0.0.1"}
    replies = []
    req._json = lambda code, payload: replies.append((code, payload))
    req._dispatch("GET")
    assert replies.pop()[0] == 403
    req.headers[TOKEN_HEADER] = "fixture"
    req._dispatch("GET")
    assert replies.pop()[1]["attempt"] == 1
    req._dispatch("POST")
    assert replies.pop()[0] == 405 and len(calls) == 3


def test_evaluator_has_no_order_or_signature_entry_points():
    forbidden = {"package_cmd", "gateway", "gateway_host", "package_manager", "ed25519", "subprocess",
                 "sign", "sign_manifest", "sign_control", "approve", "push", "arm_real", "keygen", "Desk", "import_module"}
    for name in ("auto_preview", "preview_metrics", "preview_evidence", "preview_draft"):
        tree = ast.parse((PROJECT/f"src/fx/live/{name}.py").read_text())
        identifiers = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    identifiers.add(node.func.id)
                if isinstance(node.func, ast.Attribute):
                    identifiers.add(node.func.attr)
            elif isinstance(node, (ast.ImportFrom, ast.Import)):
                for word in [getattr(node, "module", "") or "", *(a.name for a in node.names)]:
                    identifiers.update(word.split("."))
        assert not identifiers.intersection(forbidden)
    static = PROJECT/"src/fx/web/static"
    script = (static/"js/auto_real_preview.js").read_text()
    assert "FX.post" not in script and "只供查看，不會下單" in script
    assert 'section#auto-real-preview' in (static/"js/real.js").read_text()


def test_old_manual_package_needs_no_new_quota_file(offline_project):
    root, settings, configs, pol, base, fingerprint, account = offline_project
    value, ok = preview._quota(account, {"member:v1": "member"}, fingerprint, CUTOFF, pol,
                               root/"data/packages", root/"data/edge")
    assert ok and value["automatic"] == value["trial"] == 0


def test_account_evidence_reconciles_real_tickets_partial_replacement_and_ignores_paper(tmp_path):
    path = tmp_path/"events.jsonl"
    summary = {"workstation": WS, "login": LOGIN, "server": SERVER, "seq": 15,
               "positions": [{"strategy": "p:v1", "ticket": 81, "lots": .02}]}
    events = []
    def emit(kind, data, cid=None):
        n = len(events) + 1
        events.append({"kind": kind, "data": data, "cid": cid, "id": n, "seq": n, "strategy": "p:v1",
                       "workstation": WS, "login": LOGIN, "received_at": CUTOFF.isoformat()})
    emit("gateway_start", {"account": {"server": SERVER, "login": LOGIN}})
    emit("paper_fill", {"ticket": 204, "lots": 1})
    emit("command", {"action": "open", "leg_id": "x", "lots": .03}, "c1")
    emit("result", {"result": {"status": "done", "ticket": 80, "lots": .03}}, "c1")
    emit("command", {"action": "close", "leg_id": "x", "lots": .01}, "c2")
    emit("result", {"result": {"status": "done", "lots": .01, "rest_ticket": 81}}, "c2")
    path.write_text("\n".join(json.dumps(e) for e in events))
    evidence._account_tickets(path, summary, CUTOFF)
    with pytest.raises(ValueError, match="實票"):
        evidence._account_tickets(path, {**summary, "positions": []}, CUTOFF)
    emit("command", {"action": "open", "leg_id": "y", "lots": .1}, "c3")
    path.write_text("\n".join(json.dumps(e) for e in events))
    with pytest.raises(ValueError, match="指令"):
        evidence._account_tickets(path, summary, CUTOFF)
