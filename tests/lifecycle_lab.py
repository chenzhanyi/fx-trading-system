"""A disposable research installation. Only strategy inputs and synthetic quotes are supplied."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
import yaml

from fx.data import config, store
from fx.data.quality import open_mask


PROJECT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "lifecycle"
SOURCE = "fixture-real"
HOST = "fixture-station"
CODE = "synthetic_alpha"
DUPLICATE = "synthetic_beta"
WEAK = "synthetic_weak"
SYMBOL = "EURUSD"
SESSION = {"week_open": "Mon 08:00", "week_close": "Mon 08:40", "daily_break": None}


def synthetic_market(start, end, *, trend=1, split=False):
    """Every in-session minute is present, including across DST, with no gap exemptions."""
    grid = pd.date_range(start, end, tz="UTC", freq="min", inclusive="left")
    times = grid[open_mask(grid, SESSION)]
    slopes = np.ones(len(times)) * trend
    if split:
        slopes *= np.where(times.minute % 10 < 5, 1, -1)
    change = .00030 * slopes
    mid = 1.20 + np.cumsum(change) - change
    bars = pd.DataFrame({"time": times, "volume": 1., "source": SOURCE})
    for side, offset in (("bid", 0.), ("ask", .00005)):
        op, close = mid + offset, mid + offset + change
        bars[f"{side}_open"] = op
        bars[f"{side}_close"] = close
        bars[f"{side}_high"] = np.maximum(op, close) + .00001
        bars[f"{side}_low"] = np.minimum(op, close) - .00001
    return bars


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def initialize(root):
    """Separate real CLI subprocesses resolve ROOT from their own copy of the current source."""
    config_dir = root / "config"
    config_dir.mkdir()
    shutil.copytree(PROJECT / "src" / "fx", root / "src" / "fx",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("screen_v2.yaml", "含糊詞表.txt", "real03_gap_spread_v2.yaml"):
        shutil.copyfile(PROJECT / "config" / name, config_dir / name)
    settings = yaml.safe_load((PROJECT / "config" / "settings.yaml").read_text())
    # Scheduling and installation paths are local. Screening, costs, sizing and risk use the commitments.
    settings["screen"]["workers"] = 1
    settings["shadow"] = {"directory": "data/shadow", "closures": [],
                          "auto_enroll": {"enabled": True, "sources": {SYMBOL: SOURCE}}}
    settings["bridge"] = {"source_workstations": {SOURCE: HOST}}
    settings["live_gateway"]["routing"] = "config/live_routing.yaml"
    (config_dir / "settings.yaml").write_text(yaml.safe_dump(settings, allow_unicode=True))
    specs = yaml.safe_load((PROJECT / "config" / "symbols.yaml").read_text())
    # A short weekly synthetic exchange session keeps full forward-time replay affordable.
    specs[SYMBOL]["session"] = SESSION
    (config_dir / "symbols.yaml").write_text(yaml.safe_dump(specs, allow_unicode=True))
    routing = {"active_account": "lab", "accounts": {"lab": {"server": "Fixture-Demo", "login": None,
                                                             "require_demo": True}},
               "symbol_map": {SYMBOL: SYMBOL}, "strategies": [],
               "lot_policy": {"base_lots": .01},
               "probe": {"symbol": SYMBOL, "magics": [20260101, 20260102]}}
    (config_dir / "live_routing.yaml").write_text(yaml.safe_dump(routing))
    git(root, "init", "-q")
    for key, value in (("user.name", "Synthetic lifecycle"), ("user.email", "fixture@example.invalid"),
                       ("commit.gpgsign", "false"), ("core.hooksPath", os.devnull)):
        git(root, "config", key, value)


def isolate(root, patch):
    from fx.screen import v2_rules

    patch.setattr(config, "ROOT", root)
    patch.setattr(config, "CONFIG_DIR", root / "config")
    patch.setattr(v2_rules, "DEFAULT_CONFIG", root / "config" / "screen_v2.yaml")
    # pytest's general fixtures redirect the family ledger and logs separately. Our CLI
    # workers, the tracker and the read-only web judges must all see the same installation.
    settings = yaml.safe_load((root / "config" / "settings.yaml").read_text())
    patch.setattr(config, "settings", lambda: settings)
    patch.setattr(config, "path", lambda key: root / settings[key])
    for key, path in {"FX_STRATEGIES_DIR": root / "strategies", "FX_DATA_DIR": root / "data",
                      "FX_RUNS_DIR": root / "runs", "FX_LIVE_DIR": root / "data/live",
                      "FX_SHADOW_DIR": root / "data/shadow", "FX_MASTER_DIR": root / "data/master",
                      "FX_LIVE_MOUNTS_DIR": root / "data/mounts", "FX_LIVE_TARGETS_DIR": root / "data/targets",
                      "FX_BRIDGE_STATE": root / "data/bridge.json", "FX_PACKAGE_KEY": root / "unused.key",
                      "PYTHONPATH": root / "src"}.items():
        patch.setenv(key, str(path))
    for key in ("FX_SCREEN_WORKER", "FX_SCREEN_BATCH_SHA256", "FX_SCREEN_EXPECTED_VERSION", "FX_ENTRYPOINT"):
        patch.delenv(key, raising=False)
    patch.syspath_prepend(str(PROJECT / "scripts"))
    import main_batch_coordinator as coordinator
    import track_main_batch_second_round as tracker

    state_dir = root / ".cache" / "coordinator"
    patch.setattr(coordinator, "MANIFEST", root / "manifest.json")
    patch.setattr(tracker, "STATE_DIR", state_dir)
    patch.setattr(tracker, "PAUSE_FILE", state_dir / "PAUSE")
    patch.setattr(tracker, "ROOT", root)

    def console_read(path):
        # A quiet synthetic console. The tracker still enforces its manifest, locks and preflight.
        endpoints = {"/api/inbox/plan": {"plan": None}, "/api/gen": {"queue": {}},
                     "/api/screen/jobs": {"jobs": []}, "/api/shadow": []}
        return endpoints[path]

    patch.setattr(coordinator, "json_request", console_read)
    return settings


def freeze_strategy(root, code):
    from fx.genflow.state import ORIGINAL_NAME, SOURCE_DIR
    directory = root / "strategies" / code
    source = directory / SOURCE_DIR
    source.mkdir(parents=True)
    sheet = (FIXTURES / "規則單.md").read_text().replace(CODE, code)
    implementation = (FIXTURES / "strategy.py").read_text()
    if code == WEAK:
        sheet = sheet.replace("為十分鐘的整倍數", "除以十餘五")
        implementation = implementation.replace("minute % 10 == 0", "minute % 10 == 5")
    (source / ORIGINAL_NAME).write_text(f"合成原始想法 {code}\n{sheet}")
    (directory / "規則單.md").write_text(sheet)
    (directory / "strategy.py").write_text(implementation)
    return verify_and_freeze(directory)


def verify_and_freeze(directory):
    from fx.stratgen.freeze import freeze
    from fx.stratgen.lint import lint
    from fx.stratgen.verify import verify

    report = lint(directory)
    assert not report.errors, report.errors
    result = verify(directory, start="2017-01-01", end="2017-01-17", progress=lambda _: None)
    assert result["passed"] and result["n_trades"] > 0, result["checks"]
    return freeze(directory)


def keep_alternate_freeze(root, directory):
    # Before any validation, prepare a legitimate second freeze for the stale-deployment scenario.
    # The immutable Git tag lets that test deploy it without editing either freeze or a screen receipt.
    rel = directory.relative_to(root).as_posix()
    sheet = directory / "規則單.md"
    sheet.write_text((FIXTURES / sheet.name).read_text().replace("| 版本 | 1 |", "| 版本 | 2 |"))
    assert verify_and_freeze(directory)["version"] == 2
    git(root, "commit", "-qam", "演練備用凍結版本")
    git(root, "tag", "synthetic-v2")
    git(root, "restore", "--source=HEAD^", "--staged", "--worktree", "--", rel)
    git(root, "commit", "-qm", "用第一版提交本次演練")


def submit_first_round(root, codes):
    from fx.operations.tune_registration import register
    from fx.operations.tune_batch import TuneBatchRunner
    from fx.screen import core
    from fx.web.api import App
    from fx.web.jobs import JobManager
    from fx.web.optimize_manager import Optimizer
    from fx.web.screen_jobs import ScreenJobManager
    from fx.web.formal_tuning import _ConsoleClient

    data = root / "data"
    store.merge_write(data, SYMBOL, synthetic_market("2017-01-01", "2017-04-04"))
    store.merge_write(data, SYMBOL, synthetic_market("2022-01-01", "2022-04-05", split=True))
    app = App(root / "runs", data, config.settings()["segments"], config.symbols(), {},
              strategies_dir=root / "strategies")
    jobs = JobManager(app, workers=1, cwd=root)
    optimizer = Optimizer(jobs)
    screens = ScreenJobManager(app.strategies_dir, data, cwd=root, state_dir=app.runs_dir / "_screen")
    client = _ConsoleClient(SimpleNamespace(optimizer=optimizer, screen_jobs=screens, app=app))
    receipts = {}
    try:
        for code in codes:
            directory = root / "strategies" / code
            frozen = freeze_strategy(root, code)
            git(root, "add", "--", str(directory.relative_to(root)))
            git(root, "commit", "-qm", "合成凍結版本", "--", str(directory.relative_to(root)))
            if code == CODE:
                keep_alternate_freeze(root, directory)
            plan = register(root, directory, frozen)
            runner = TuneBatchRunner(plan, repo_root=root, client=client, progress=lambda _: None,
                                     screen_worker="local")
            deadline = time.monotonic() + 100
            while not runner.finished() and time.monotonic() < deadline:
                runner.tick(choose_worker=lambda *_: "local")
                time.sleep(.05)
            stage = runner.state["strategies"][code]
            assert stage["phase"] == "done", stage
            assert stage["plateau"]["status"] == "selected"
            while time.monotonic() < deadline:
                receipt = client.screen_job(code)
                if receipt["state"] not in ("queued", "running"):
                    break
                time.sleep(.05)
            assert receipt["state"] == "done", receipt
            record = core.read_record(directory)
            assert receipt["record_state"] == "current"
            assert receipt["record_code_sha256"] == record["code_sha256"] == frozen["code_sha256"]
            receipts[code] = receipt
    finally:
        screens.shutdown()
        optimizer.close()
        jobs.shutdown()
    return receipts


def register_batch(root, receipts, patch):
    """Feed the frozen strategy identities and actual job receipts to the batch adjudicator."""
    import main_batch_coordinator as co
    import main_batch_screening as screening

    codes = list(receipts)
    batch = {"number": 1, "keys": codes, "family_ids": {code: code for code in codes},
             "idea_snapshots": {code: {"index_symbol": SYMBOL, "fingerprint": hashlib.sha256(
                 (root / "strategies" / code / "來源" / "01-原始說明.md").read_bytes()).hexdigest()}
                 for code in codes}}
    from fx.screen.v2_rules import canonical_hash
    batch["sha256"] = canonical_hash(batch)
    manifest = {"batches": [batch]}
    manifest["manifest_sha256"] = canonical_hash(manifest)
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False))
    rows = {code: {"code": code, "version": r["version"], "state": r["state"], "symbol": SYMBOL,
                   "family_id": batch["family_ids"][code]} for code, r in receipts.items()}
    assert screening.finalize_batch_results(root / "strategies", batch["sha256"], rows) is None
    patch.setattr(co, "FORMAL_ROOT", root)
    patch.setattr(co, "REPORTS", root / "reports")
    patch.setattr(co, "read_quota", lambda: None)  # isolated batch has no external quota provider
    final = {"id": "synthetic-batch",
             "items": [{"key": code, "code": code, "status": receipts[code]["state"]} for code in codes]}
    report = co.build_report(manifest, batch, final, {}, rows, list(receipts.values()), {}, {})
    return co.write_report(report)


def freeze_costs():
    from fx.screen import holdout_cost

    samples = {}
    for symbol in holdout_cost.SYMBOLS:
        spec = config.symbol(symbol)
        # The two instrument inputs have live spread samples over three separate weeks.
        dates = pd.date_range("2023-01-02T13:00Z", periods=3, freq="7D")
        minutes = pd.DatetimeIndex([d + pd.Timedelta(minutes=i) for d in dates for i in range(40)])
        samples[symbol] = pd.DataFrame({"time": minutes, "recv_time": minutes + pd.Timedelta(seconds=61),
                                        "digits": spec["digits"], "point": 10.0 ** -spec["digits"],
                                        "spread_avg": 5., "spread_n": 3, "backfill": False, "ask_rule": "live_avg"})
    profile = holdout_cost.build_profile(samples, config.symbols(), cutoff="2023-02-01T00:00Z")
    return holdout_cost.freeze(profile, holdout_cost.default_store())


def enrollment_time():
    # A synthetic clock after the real screening receipt, at the following Monday's NY opening.
    day = pd.Timestamp.now("America/New_York").normalize()
    return (day + pd.DateOffset(days=(7 - day.day_of_week), hours=8)).tz_convert("UTC")


def scan(settings):
    from fx.shadow import enroll, runner
    return enroll.scan(runner.journal_root(), config.ROOT / "strategies", settings, config.symbols(),
                       inventory=[], hosts={}, bridge_view=quote_sources, local_total=32768,
                       local_free=lambda: 16384)


def quote_sources():
    return {"sources": [{"id": SOURCE, "server": "Fixture Real", "state": "online",
                         "symbols": [{"symbol": SYMBOL, "last_bar": enrollment_time().isoformat()}]}]}


def track(root, settings, *, run_cli=None):
    import track_main_batch_second_round as tracker
    from fx.screen.v2_holdout_status import configured_paths

    ledger, audit = configured_paths(settings)
    assert tracker.run_tracker(reports_dir=root / "reports", ledger_path=ledger, audit_path=audit,
                               run_cli=run_cli) == 0
    return json.loads((root / "reports" / "batch-01.json").read_text())["second_round_tracking"]


def run_guarded(candidate):
    from fx.screen.v2_second_round import run_family

    run_family(candidate["family_id"], symbol=candidate["symbol"])
    return {"returncode": 0}


def count_holdout_reads(root, patch):
    """Observe the real synthetic parquet reader, and verify authorization before every read."""
    import sqlite3
    from contextlib import closing
    from fx.screen.v2_holdout_status import configured_paths

    reads = []
    original = store.read_m1

    def observed(data_dir, symbol, *, years):
        assert Path(data_dir).resolve() == (root / "data").resolve()
        if max(years) >= 2024:
            ledger, _ = configured_paths()
            with closing(sqlite3.connect(f"{ledger.as_uri()}?mode=ro", uri=True)) as db:
                reserved, = db.execute("SELECT status FROM holdout_reservations WHERE version_id=?",
                                       (f"{CODE}:v1",)).fetchone()
            assert reserved == "reserved"
            reads.append(symbol)
        return original(data_dir, symbol, years=years)

    patch.setattr(store, "read_m1", observed)
    return reads


def mature_shadow(journal, *, end, wide_spread_after=None, host=None):
    from fx.bridge.livestore import LiveStore
    from fx.shadow.runner import Pipeline

    cfg, status = journal.info()
    start = pd.Timestamp(cfg["start"])
    frame = synthetic_market(start, end, trend=8)
    if status.get("as_of"):
        frame = frame.loc[frame.time >= pd.Timestamp(status["as_of"])].copy()
    if wide_spread_after is not None:
        asks = [f"ask_{k}" for k in ("open", "high", "low", "close")]
        frame.loc[frame.time >= wide_spread_after, asks] += 2.0
    frame["point"], frame["digits"], frame["ticks"] = .00001, 5, 1
    frame["recv_time"] = frame["time"] + pd.Timedelta(seconds=61)
    frame["ask_rule"] = "live_avg"
    frame["backfill"] = False
    store_live = LiveStore(config.data_dir() / "live")
    store_live.write(SOURCE, SYMBOL, frame)
    pipeline = Pipeline(journal, store_live, delay_s=0, host=host)
    try:
        return pipeline.tick(now=end + pd.Timedelta(seconds=61))
    finally:
        pipeline.close()


def mount_console(root, settings, patch):
    from fx.live.mounts import MountStore
    from fx.web.api import App
    from fx.web.console import Console
    from fx.web.live_mounts import LiveMounts

    app = App(root / "runs", root / "data", settings["segments"], config.symbols(), {},
              strategies_dir=root / "strategies")
    console = Console(app, settings=settings)
    patch.setattr(console, "bridge_view", quote_sources)
    return LiveMounts(console, MountStore(root / "data/mounts"), root=root)


def mount_and_draft(root, settings, journal, patch):
    from fx.live import package_cmd
    from fx.shadow import edge_cmd, runner
    from test_shadow_edge_cmd import FakeRemote

    mounts = mount_console(root, settings, patch)
    judgment = mounts.eligibility(CODE)
    assert {check["key"]: check["ok"] for check in judgment["checks"]} == {
        "frozen": True, "screen": True, "holdout": True, "shadow": True, "symbol": True}, judgment
    _, mounted = mounts.mount({"account": SOURCE, "strategy": CODE})
    remote = FakeRemote(root / "synthetic-station")
    ctx = package_cmd.context_from_settings(settings, judge_fn=mounts.eligibility, mounts_dir=root / "data/mounts")
    pid = journal.info()[0]["id"]
    seed = edge_cmd.seed(runner.journal_root(settings), ctx.edge_dir, pid, HOST, "edge", remote)
    assert seed["phase"] == "edge"
    desk = package_cmd.Desk(ctx, HOST)
    draft = desk.draft()
    entry, = draft["entries"]
    assert draft["approved"] is None and draft["eligible_all"] and draft["account"] == SOURCE
    assert all(entry["eligibility"].values()) and entry["pipeline"] == pid and entry["mode"] == "paper"
    assert draft["notes"][pid]["source"] == "掛載 " + mounted["mount"]["id"]
    assert desk.load_draft(draft["id"]) == draft and not desk.signed_versions()



def stop_process(root, stage, start):
    """A child terminates at a durable boundary, without returning through Python cleanup."""
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), stage, str(root), start.isoformat()],
                            cwd=root, capture_output=True, text=True, timeout=60)
    assert result.returncode == 73 and stage in result.stdout, (result.returncode, result.stdout, result.stderr)


def crash_at_boundary(stage, root, start):
    import pytest
    from fx.shadow import enroll, runner

    assert config.ROOT.resolve() == root.resolve() and root != PROJECT

    def stop():
        print(stage, flush=True)
        os._exit(73)

    with pytest.MonkeyPatch.context() as patch:
        settings = isolate(root, patch)
        if stage == "holdout-read":
            reads = count_holdout_reads(root, patch)
            read = store.read_m1

            def market(*args, **kwargs):
                frame = read(*args, **kwargs)
                if reads:
                    assert not frame.empty and reads == [SYMBOL]
                    stop()
                return frame

            patch.setattr(store, "read_m1", market)
            track(root, settings, run_cli=run_guarded)
        elif stage == "journal-created":
            def clock():
                if list(runner.journals(runner.journal_root())):
                    stop()
                return start.isoformat()

            patch.setattr(runner, "now_utc", lambda: start)
            patch.setattr(enroll, "_now", clock)
            scan(settings)
        raise AssertionError(f"did not reach {stage}")


if __name__ == "__main__":
    crash_at_boundary(sys.argv[1], Path(sys.argv[2]), pd.Timestamp(sys.argv[3]))
