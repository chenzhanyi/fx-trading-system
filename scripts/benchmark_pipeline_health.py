"""Offline timings on deterministic, pre-2024 synthetic inputs. No listeners or workers.

Use --case to select operations. For paired master timings, supply a trusted
previous copy of fx/master/core.py with --reference-master. Each measurement
uses a fresh output directory. Both versions read the same synthetic inputs.
"""
from __future__ import annotations

import argparse
import cProfile
import hashlib
import importlib.util
import json
import pstats
import resource
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from statistics import median
from unittest.mock import patch

import numpy as np
import pandas as pd
import yaml

from fx.backtest import Close, Open, run_backtest
from fx.bridge.livestore import LiveStore
from fx.bridge.receiver import BridgeConfig, Receiver
from fx.data import quality, store
from fx.edge.outbox import Outbox
from fx.genflow import state
from fx.inbox.scan import parse_file
from fx.live import risk_gate
from fx.live.journal import Journal
from fx.master import builder, core
from fx.master.policy import POLICY_PATH, load_policy, validate
from fx.master.store import MasterStore
from fx.operations.manager_snapshot import present_snapshot
from fx.regime import labels_v3
from fx.screen.v2_bootstrap import bootstrap_summary
from fx.stratgen.sheet import parse
from fx.tuning.plateau import select_plateau_centre


START = pd.Timestamp("2021-02-03T08:00:00Z")
SYMBOL = "EURUSD"
SESSION = {"week_open": "Sun 17:00", "week_close": "Fri 17:00"}
SPEC = {"session": SESSION, "pip_size": .0001, "digits": 5, "contract_size": 100_000,
        "min_lot": .01, "lot_step": .01, "quote_currency": "USD"}
N_BARS = 360


def bars(n, start=START):
    times = pd.date_range(start, periods=n, freq="min")
    mid = 1.1 + np.arange(n) % 29 * .00001
    rows = pd.DataFrame({"time": times, "source": "synthetic", "volume": 10.,
                         "recv_time": times + timedelta(minutes=1), "ticks": 10,
                         "backfill": False, "ask_rule": "live_avg", "digits": 5, "point": .00001,
                         "spread_close": 12, "spread_avg": 12, "spread_max": 12, "spread_n": 10})
    for side, spread in (("bid", 0), ("ask", .00012)):
        for field, change in (("open", 0), ("high", .00002), ("low", -.00002), ("close", .00001)):
            rows[f"{side}_{field}"] = (mid + spread + change).round(5)
    return rows


def packet(n):
    epoch = int(START.timestamp())
    bars_ = [{"t": epoch + i * 60, "o": 1.1, "h": 1.1001, "l": 1.0999, "c": 1.1,
              "v": 10, "bf": 0, "off": 0, "sp": {"c": 12, "avg": 12, "max": 12, "n": 10}}
             for i in range(n)]
    now = epoch + n * 60
    data = {"proto": 1, "ea": "1.0", "source": {"server": "synthetic", "company": "fixture"},
            "times": {"server": now, "gmt": now, "local": now}, "sym": SYMBOL, "digits": 5,
            "point": .00001, "spread_now": 12, "range": {"from": epoch, "to": now - 60}, "bars": bars_}
    return json.dumps(data).encode()


def bridge_case(root):
    body = packet(120)
    recv = Receiver(BridgeConfig(symbol_map={SYMBOL: SYMBOL}), {SYMBOL: SPEC}, root / "live",
                    root / "state.json", now=lambda: START.timestamp() + 120 * 60)
    for _ in range(2):
        code, reply = recv.handle("/bridge/v1/bars", body)
        if code != 200:
            raise ValueError(reply)
    rows = recv.store.read("synthetic", SYMBOL)
    counts = recv.state["sources"]["synthetic"]["symbols"][SYMBOL]["counts"]
    assert rows["time"].is_unique and len(rows) == 120 and counts["replaced"] == 120
    return {"unique": len(rows), "replaced": counts["replaced"]}


def edge_case(root):
    body = packet(1)
    out = Outbox(root, writer=True, now=START.timestamp)
    try:
        for i in range(128):
            out.append("bars", "/bridge/v1/bars", body, START.timestamp() + i)
    finally:
        out.close()
    reader = Outbox(root)
    assert reader.verify()["ok"]
    rows = reader.read(1, max_n=128)
    assert [r["seq"] for r in rows] == list(range(1, 129))
    return {"records": len(rows), "last_hash": rows[-1]["h"]}


def master_fixture(root, n_sources):
    policy = load_policy(POLICY_PATH)
    names = [*policy["priority"][:2], "synthetic-third"][:n_sources]
    digits = {name: policy["source_digits"][name] for name in names if name in policy["source_digits"]}
    policy = validate(dict(policy, start_utc=START.isoformat(), priority=names, source_digits=digits))
    live_root = root / "input"
    for i, name in enumerate(names):
        frame = bars(N_BARS)
        # Keep the single-source case publishable. The two- and three-source
        # runs contain missing and late primary bars and periods of disagreement.
        if i == 0 and n_sources > 1:
            frame = frame.loc[frame.index % 47 != 11].copy()
            frame.loc[frame.index % 31 == 14, "recv_time"] += timedelta(seconds=145)
        if i == n_sources - 1 and n_sources > 1:
            frame.loc[frame.index % 80 >= 40, [*core.BID, *core.ASK]] += .004
        LiveStore(live_root).write(name, SYMBOL, frame)

    def run(root):
        dest = MasterStore(root)
        master = builder.MasterBuilder(LiveStore(live_root), dest, {SYMBOL: SPEC}, policy)
        now = START + timedelta(minutes=N_BARS, seconds=4)
        status = master.advance(SYMBOL, now=now)
        assert status["published_last_pass"] == N_BARS
        chain = dest.verify_chain(SYMBOL)
        assert chain["ok"] and chain["rows"] == N_BARS
        files = dest.day_files(SYMBOL)
        digests = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        frame = dest.read(SYMBOL, kinds=None)
        return {"advance_ms": status["elapsed_ms"], "rows": len(frame), "files": digests,
                "chain": dest.frontier(SYMBOL)[2],
                "sources": frame["source"].value_counts().to_dict(), "waiting": status["waiting"]}

    return run


def data_case(root):
    frame = bars(4096)[store.M1_COLS].drop(index=[21, 22, 23])
    store.merge_write(root, SYMBOL, frame)
    store.merge_write(root, SYMBOL, frame.tail(128))
    saved = store.read_m1(root, SYMBOL, years=[2021])
    report = quality.year_stats(saved, SPEC, 1)
    assert report["rows"] == 4093 and report["duplicates"] == 0 and report["longest_gap_min"] == 3
    return {"rows": len(saved), "gaps": report["gaps"], "max_gap": report["longest_gap_min"]}


class AlternatingStrategy:
    def on_bar(self, ctx):
        if ctx.position:
            return Close("synthetic")
        return Open("long", 1.09)


def backtest_case(root):
    result = run_backtest(bars(720)[store.M1_COLS], AlternatingStrategy(), symbol=SYMBOL, spec=SPEC,
                          timeframe="M5", segments={"holdout": ["2024-01-01", None]})
    assert len(result.trades) > 0
    return {"trades": len(result.trades), "closed_balance": result.balance}


def tuning_case(root):
    axes = {"fast": list(range(15)), "slow": list(range(16, 31))}
    cases = [{"params": {"fast": x, "slow": y}, "n_trades": 50,
              "expectancy_pips": 5 - abs(x - 7) / 2 - abs(y - 23) / 2}
             for x in axes["fast"] for y in axes["slow"]]
    row = select_plateau_centre(axes, cases)
    assert row["status"] == "selected"
    return {"points": len(row["points"]), "selected": row["params"]}


def screen_case(root):
    times = pd.date_range(START, periods=180, freq="5min")
    trades = [{"entry_time": t, "exit_time": t + timedelta(minutes=10)} for t in times]
    values = np.sin(np.arange(len(times))) + .25
    result = bootstrap_summary(trades, values, confidence=.95)
    return {"rows": result["n_trades"], "replicates": result["replicates"], "bound": result["lower_bound"]}


def regime_case(root):
    config_path = Path(__file__).resolve().parents[1] / "config" / "regime_v3.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    frame = bars(2880, start=pd.Timestamp("2020-02-04T22:00:00Z"))[store.M1_COLS]
    context = labels_v3.build_context(frame, config, symbol=SYMBOL)
    labels = labels_v3.build_labels(frame, "M15", config, context=context, symbol=SYMBOL)
    assert len(context) == 12 and len(labels) == 192
    return {"h4": len(context), "m15": len(labels), "complete_h4": int(context["complete"].sum())}


def generation_fixture(root):
    for i in range(64):
        d = state.create(root, code=f"synthetic_{i}", text="FX视频研究想法人工交接包\n单个想法 I1 合成規則",
                         symbol=SYMBOL, tf_hint="M5",
                         auto_freeze=False, filename="fixture.md")
        (d / "規則單.md").write_text("# 合成規則\n\n## 入場\n- **E1**〔原文〕 合成條件。\n", encoding="utf-8")

    def run(_):
        directories = state.list_dirs(root)
        labels = [state.label(state.read(d)) for d in directories]
        n_rules = sum(len(parse(d / "規則單.md").rules) for d in directories)
        n_ideas = sum(len(parse_file(d / state.SOURCE_DIR / state.ORIGINAL_NAME)["packet"]["ideas"])
                      for d in directories)
        assert n_ideas == n_rules == len(labels) == 64 and set(labels) == {"已導入"}
        return {"tasks": len(labels), "parsed_rules": n_rules, "inbox_ideas": n_ideas}

    return run


def operations_case(root):
    raw = {"services": [{"id": k, "state": "running"} for k in ("bridge", "shadow", "genflow", "edge-pull")],
           "pull": {"state": "partial", "steps": [{"id": "synthetic", "state": "partial"}]},
           "batches": {"batches": [{"id": f"b{i}", "version": 1, "state": "queued", "kind": "main",
                                   "batch_number": i} for i in range(128)]}}
    view = present_snapshot(raw, root=root)
    assert all(b["status_level"] == "waiting" for b in view["batches"]["batches"])
    return {"batches": len(view["batches"]["batches"]), "pull": view["manager_digest"]["pull"]["level"]}


def execution_input():
    cfg = risk_gate.RiskConfig()
    return {"v": 2, "cfg": cfg.normalized(), "cfg_hash": cfg.config_hash, "items": [],
            "intent": {"symbol": SYMBOL, "direction": "long", "price": 1.1, "stop": 1.095, "lots": .01},
            "strategy": {"id": "synthetic"}, "quotes": {SYMBOL: {"bid": 1.1, "ask": 1.1001}},
            "specs": {SYMBOL: SPEC}, "account": {"equity": 10_000., "currency": "USD",
                                                 "halted": False, "daily_locked": False},
            "market": {"decision_ns": START.value, "recv_ns": START.value}, "system": {"realized": {}}}


def execution_fixture(root):
    current = execution_input()
    stale = dict(current, market=dict(current["market"], recv_ns=START.value - 600_000_000_000))
    accepted, denied = (risk_gate.evaluate(inp) for inp in (current, stale))
    assert accepted["accepted"] and denied["reasons"] == ["market_stale"]
    path = root / "synthetic.sqlite3"
    journal = Journal(path)
    try:
        for i in range(250):
            for inp, decision in ((current, accepted), (stale, denied)):
                journal.append(START.timestamp() + i, "paper_decision", "synthetic", None,
                               {"inputs": inp, "decision": decision})
    finally:
        journal.close()

    def run(_):
        report = risk_gate.replay_decisions(path)
        assert report["ok"] and report["decisions"] == report["paper_decisions"] == 500 and report["refused"] == 250
        return {"replayed": report["decisions"], "stale_denied": report["refused"],
                "mismatches": len(report["mismatches"])}

    return run


CASES = {"bridge": bridge_case, "edge": edge_case, "master1": None, "master2": None, "master3": None,
         "data": data_case, "backtest": backtest_case, "tuning": tuning_case, "screen": screen_case,
         "regime": regime_case, "generation": None, "operations": operations_case, "execution": None}


def reference_module(path):
    spec = importlib.util.spec_from_file_location("fx.master._benchmark_reference", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def benchmark(root, case, rounds, reference=None, profile=False):
    if case.startswith("master"):
        run = master_fixture(root, int(case[-1]))
    elif case == "generation":
        run = generation_fixture(root / "source")
    elif case == "execution":
        run = execution_fixture(root)
    else:
        run = CASES[case]
    variants = {"current": core.run_decisions}
    if reference is not None and case.startswith("master"):
        variants = {"reference": reference.run_decisions, **variants}
    timings = {name: [] for name in variants}
    cpu = {name: [] for name in variants}
    advance_times = {name: [] for name in variants}
    expected = None
    for i in range(rounds + 1):
        order = list(variants) if i % 2 else list(reversed(variants))
        for name in order:
            out = root / f"{i}-{name}"
            out.mkdir(parents=True)
            with patch.object(builder, "run_decisions", variants[name]):
                start_wall, start_cpu = time.perf_counter(), time.process_time()
                value = run(out)
                wall_ms = (time.perf_counter() - start_wall) * 1000
                cpu_ms = (time.process_time() - start_cpu) * 1000
            advance_ms = value.pop("advance_ms", None)
            if expected is None:
                expected = value
            if value != expected:
                raise AssertionError((case, name, expected, value))
            if i:  # warm-up excluded
                timings[name].append(wall_ms)
                cpu[name].append(cpu_ms)
                if advance_ms is not None:
                    advance_times[name].append(advance_ms)
    samples = {name: {"wall_ms": round(median(timings[name]), 3), "cpu_ms": round(median(cpu[name]), 3),
                      "wall_samples_ms": [round(x, 3) for x in timings[name]]} for name in variants}
    for name, durations in advance_times.items():
        if durations:
            samples[name]["advance_ms"] = round(median(durations), 3)
    if profile:
        for name in variants:
            out = root / f"profile-{name}"
            out.mkdir()
            with patch.object(builder, "run_decisions", variants[name]):
                profiler = cProfile.Profile(timer=time.process_time)
                profiler.runcall(run, out)
            stats = pstats.Stats(profiler).stats
            reference_path = str(Path(reference.__file__).resolve()) if reference is not None else None
            calls = sorted(((data[3], f"{Path(key[0]).stem}.{key[2]}", data[1]) for key, data in stats.items()
                            if "/src/fx/" in key[0] or key[0] == reference_path), reverse=True)
            samples[name]["profile_cpu_ms"] = [(fn, count, round(s * 1000, 2)) for s, fn, count in calls[:12]]
            if case.startswith("master"):
                keyfile = reference_path if name == "reference" else str(Path(core.__file__).resolve())
                samples[name]["master_profile_cpu_ms"] = {key[2]: {"calls": row[1], "ms": round(row[3] * 1000, 3)}
                    for key, row in stats.items() if key[0] == keyfile and key[2] in {"health", "run_decisions"}}
    return {"timing": samples, "result": expected}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--case", choices=CASES, nargs="+", default=CASES)
    p.add_argument("--rounds", type=int, default=5)
    p.add_argument("--reference-master", type=Path, help="trusted previous fx/master/core.py")
    p.add_argument("--profile", action="store_true")
    args = p.parse_args()
    if args.rounds < 1:
        p.error("--rounds must be positive")
    ref = reference_module(args.reference_master) if args.reference_master else None
    with tempfile.TemporaryDirectory(prefix="fx-pipeline-bench-") as temp:
        cases = {}
        for case in args.case:
            cases[case] = benchmark(Path(temp) / case, case, args.rounds, ref, args.profile)
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        print(json.dumps({"rounds": args.rounds, "cases": cases,
                          "process_peak_mib": round(rss / (1024**2 if sys.platform == "darwin" else 1024), 2)},
                         ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
