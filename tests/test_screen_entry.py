from contextlib import redirect_stdout
from datetime import datetime
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fx import cli
from fx.data import config
from fx.screen import core, corr, entry, v2_rules
from fx.strategies import loader
from fx.web.screen_jobs import ScreenJobManager
from screen_util import CFG, SEGS, make_strategy


@pytest.mark.parametrize("classification", ["A", "B"])
def test_office_cache_policy_covers_only_the_assigned_a_request(tmp_path, monkeypatch, classification):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from fx.screen.remote import assigned_host
    from fx.shadow.hosts import load_hosts
    from fx.web import market_cache, optimize_remote
    from test_screen_v2_core_cohort import _freeze_v2, _v2_snapshot

    # A deployment without independent sync can still opt in for A only.
    settings = config.settings()
    settings["shadow"]["workers"]["windows-office"]["market_cache_only"] = False
    monkeypatch.setattr(config, "settings", lambda: settings)

    directory = make_strategy(tmp_path / "strategies", "office_case")
    _freeze_v2(directory, "office_case", classification)
    monkeypatch.setenv("FX_SCREEN_WORKER", "windows-office")
    monkeypatch.setattr(core, "submission_snapshot", _v2_snapshot)
    monkeypatch.setattr(core, "make_ctx", lambda **kwargs: None)
    monkeypatch.setattr(market_cache, "_transfer_lock", lambda *_: nullcontext())
    monkeypatch.setattr(market_cache, "_existing", lambda *_: set())
    monkeypatch.setattr(optimize_remote, "_upload", lambda *_a, **_kw: pytest.fail("unexpected upload"))
    assert not assigned_host("windows-office").market_cache_only

    def observe(*args, **kwargs):
        host = assigned_host("windows-office")
        assert host.market_cache_only is (classification == "A")
        assert assigned_host("windows-mt4").market_cache_only
        with ThreadPoolExecutor(max_workers=1) as pool:
            ordinary_host = pool.submit(load_hosts, config.settings()).result()["windows-office"]
        assert not ordinary_host.market_cache_only
        if classification == "A":
            item = market_cache.MarketObject("EURUSD", 2020, tmp_path / "unused", 1, "a"*64, "b"*64)
            with pytest.raises(RuntimeError, match="禁止上傳 M1"):
                market_cache.stage_objects(host, "jobs/test", [item], threading.Event())
        raise RuntimeError("end of request")

    monkeypatch.setattr(core, "screen", observe)
    with pytest.raises(RuntimeError, match="end of request"):
        entry.run_screen_request([directory], workers=1, rerun=False, tune_only=False, no_pregate=False,
                                 all_strategies=False, summary_dir=directory.parent)
    assert not assigned_host("windows-office").market_cache_only


def test_cli_and_web_request_equivalence(tmp_path, monkeypatch):
    strategy = make_strategy(tmp_path / "strategies", "entry_fixture")
    frozen = json.loads((strategy / "凍結.json").read_text(encoding="utf-8"))["current"]
    settings = {"screen": {**CFG, "pregate": {"mode": "report", "min_projected_trades": 15}},
                "segments": SEGS, "data_dir": str(tmp_path / "data"),
                "backtest": {"warmup_days": 30, "initial_balance": 10000}}
    symbols = {"EURUSD": {"pip_size": 0.0001, "contract_size": 100000}}
    system = {"files": {}, "combined": "a" * 64, "deps_combined": "b" * 64}
    now = "2024-07-01T00:00:00+00:00"
    monkeypatch.setattr(loader, "STRATEGIES_DIR", strategy.parent)
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.setattr(config, "symbols", lambda: symbols)
    monkeypatch.setattr(core, "system_sha256", lambda: system)
    monkeypatch.setattr(core, "_now", lambda: now)
    monkeypatch.setattr(core, "time", SimpleNamespace(perf_counter=lambda: 0.0))
    monkeypatch.setattr(corr, "datetime", SimpleNamespace(now=lambda _tz: datetime.fromisoformat(now)))
    monkeypatch.setattr(core, "run_many", lambda specs, **_kw: [
        {"trades": [], "n_rejects": 0, "seconds": 0.0, "cached": False} for _ in specs])
    for key in ("FX_SCREEN_EXPECTED_VERSION", "FX_SCREEN_EXPECTED_SHEET_SHA256",
                "FX_SCREEN_EXPECTED_CODE_SHA256", "FX_DATA_DIR"):
        monkeypatch.delenv(key, raising=False)

    requests, ctx_inputs, screen_inputs = [], [], []
    run_request = entry.run_screen_request
    make_ctx, screen = core.make_ctx, core.screen

    def observe_request(*args, **kwargs):
        requests.append(None)
        return run_request(*args, **kwargs)

    def observe_ctx(**kwargs):
        ctx = make_ctx(**kwargs)
        ctx_inputs.append((kwargs, ctx))
        return ctx

    def observe_screen(dirs, **kwargs):
        screen_inputs.append((dirs, kwargs))
        return screen(dirs, **kwargs)

    monkeypatch.setattr(entry, "run_screen_request", observe_request)
    monkeypatch.setattr(core, "make_ctx", observe_ctx)
    monkeypatch.setattr(core, "screen", observe_screen)

    record_path = strategy / core.RECORD_NAME
    cli_output = StringIO()
    with redirect_stdout(cli_output):
        cli.main(["screen", strategy.name])
    cli_record = record_path.read_bytes()
    record_path.unlink()

    web_output = StringIO()
    web_snapshots = []

    def run_cli_child(argv, env, _cwd, *, on_start, on_progress):
        snapshot_path = argv[argv.index("--_submission-snapshot-file") + 1]
        web_snapshots.append(Path(snapshot_path).read_bytes())
        with monkeypatch.context() as child_env, redirect_stdout(web_output):
            for key in ("FX_DATA_DIR", "FX_SCREEN_EXPECTED_VERSION", "FX_SCREEN_EXPECTED_SHEET_SHA256",
                        "FX_SCREEN_EXPECTED_CODE_SHA256", "FX_SCREEN_WORKER"):
                child_env.setenv(key, env[key])
            cli.main(argv[3:])
        for line in web_output.getvalue().splitlines():
            on_progress(line)
        return 0, web_output.getvalue()

    manager = ScreenJobManager(strategy.parent, tmp_path / "data", cwd=tmp_path, runner=run_cli_child)
    try:
        job = manager.submit(strategy.name, frozen["version"], worker="local")
        with manager._condition:
            assert manager._condition.wait_for(
                lambda: manager.get(strategy.name)["state"] in ("done", "error", "skipped"), timeout=5)
        completed = manager.get(strategy.name)
    finally:
        manager.shutdown()
    assert completed["state"] == "done", completed["message"]
    assert completed["id"] == job["id"]
    assert cli_record == record_path.read_bytes()
    assert cli_output.getvalue() == web_output.getvalue()
    assert len(requests) == len(ctx_inputs) == len(screen_inputs) == 2
    assert ctx_inputs[0] == ctx_inputs[1]
    options, ctx = ctx_inputs[0]
    assert options == {"cfg": CFG, "segments": SEGS, "workers": None,
                       "pregate_cfg": settings["screen"]}
    assert (ctx.workers, ctx.warmup_days, ctx.initial_balance) == (1, 30, 10000.0)
    assert ctx.data_dir == tmp_path / "data"
    assert ctx.pregate == {"mode": "report", "min_projected_trades": 15}
    assert screen_inputs[0][0] == screen_inputs[1][0] == [strategy]
    cli_snapshot = screen_inputs[0][1]["rules_submission"]
    assert cli_snapshot == screen_inputs[1][1]["rules_submission"]
    assert web_snapshots == [v2_rules.canonical_json(cli_snapshot).encode("utf-8")]
    assert screen_inputs[0][1]["expected_version"] is None
    assert screen_inputs[0][1]["expected_fingerprint"] is None
    assert screen_inputs[1][1]["expected_version"] == frozen["version"]
    assert screen_inputs[1][1]["expected_fingerprint"] == (frozen["sheet_sha256"], frozen["code_sha256"])
    assert screen_inputs[1][1]["request_id"] == job["id"]

    all_output = StringIO()
    with redirect_stdout(all_output):
        cli.main(["screen", "--all"])
    summary = (strategy.parent / "_篩選總表.json").read_bytes()

    # Captured before the refactor at e90bc4c with the fixed clock and synthetic run above.
    assert cli_snapshot["snapshot_sha256"] == "3119e237b16807719b05c150229122c40da0feaa1fbb09c409cabff0162b8d61"
    assert sha256(web_snapshots[0]).hexdigest() == "4731c14ba6470086235ed846615d2f81a5178e744c7378847a7f07d4ba21ff37"
    assert sha256(cli_record).hexdigest() == "ca6554ae2d8cb5c1e7bd3a15a9fda7d518f2e34f14d52e9a22aa680d28217942"
    assert sha256(record_path.read_bytes()).hexdigest() == "f1dd9ea58e5293faf9c31a2b1e5734924c3c0f428fb0964ea5224536c7bfbfd2"
    assert sha256(summary).hexdigest() == "8374f3644924ce7c6c44c63bacecce9a9e186b469731a9c61612a9e291134b7f"
    assert cli_output.getvalue() == (
        "觸發頻率預檢 entry_fixture：資料未知（無法讀取校驗記錄.json）（僅報告）\n"
        "門 1–2：調參段基準回測（1 個策略）\n"
        "entry_fixture（測試優勢策略 entry_fixture，v1，EURUSD H1）：停在門 1「筆數」\n"
        "  門 1 筆數：不通過——調參段 0 筆，門檻 ≥ 30\n"
        "  門 2 基準為正：未查\n"
        "  門 3 成本壓力：未查\n"
        "  門 4 參數鄰域：未查\n"
        "  門 5 驗證段：未查（沒有動用驗證段）\n"
        "  耗時：這個策略的回測計算 0.0 秒（命中緩存的不算）；本批耗時 0.0 秒（同批策略並行，牆鐘時間共用）\n"
        "  已寫 strategies/entry_fixture/篩選記錄.json\n"
    )
    assert all_output.getvalue() == cli_output.getvalue() + "相關性之後保留：無\n已寫 strategies/_篩選總表.json\n"


def test_cli_hash_valid_malformed_snapshot_uses_snapshot_refusal(tmp_path, monkeypatch):
    strategy = make_strategy(tmp_path / "strategies", "malformed_snapshot")
    monkeypatch.setattr(loader, "STRATEGIES_DIR", strategy.parent)
    snapshot_path = tmp_path / "submission.json"
    raw = b"[]"
    snapshot_path.write_bytes(raw)
    digest = sha256(raw).hexdigest()

    with pytest.raises(SystemExit) as error:
        cli.main(["screen", "--_submission-snapshot-file", str(snapshot_path),
                  "--_submission-snapshot-file-sha256", digest, strategy.name])

    assert error.value.code == "篩選沒有運行：篩選規則快照格式無效；請重新提交任務"
