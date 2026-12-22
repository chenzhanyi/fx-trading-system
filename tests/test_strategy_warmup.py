"""策略暖機的實際交易日、行情邊界、歷史重現與派工快照。"""
import json

import pandas as pd

from fx.data import config, store
from fx.data.resample import bucket_bounds
from fx.screen import core
from fx.stratgen import verify, warmup
from fx.web.api import App
from fx.web.jobs import JobManager
from fx.web.optimize_manager import Optimizer
from screen_util import CFG, SEGS, make_strategy

DAILY = """
## 所需數據

| 週期 | 回看根數 | 用途 |
|---|---|---|
| D1 | `max(entry_hour * 10, 60)` | 趨勢 |
| H4 | 4 | 進場 |
| M1 | 1 | 時鐘 |
"""


def days_frame():
    # 每日只放兩個分鐘，跨紐約夏令時、週末及假日。23:00 的交易日尚未收盤。
    t = pd.bdate_range("2022-10-01", "2023-12-29", tz="UTC") + pd.Timedelta(hours=13)
    t = t[t.strftime("%m-%d") != "12-25"]
    return pd.DataFrame({"time": t.union(t + pd.Timedelta(minutes=1))})


def save_times(data, frame):
    root = store.m1_dir(data, "EURUSD")
    root.mkdir(parents=True, exist_ok=True)
    for year, part in frame.groupby(frame.time.dt.year):
        part.to_parquet(root / f"{year}.parquet", index=False)
    return root


def test_actual_closed_bars_and_default_floor(tmp_path):
    d = make_strategy(tmp_path, extra=DAILY)
    start = pd.Timestamp("2023-12-30", tz="UTC")
    frame = days_frame()
    frame.loc[len(frame)] = start - pd.Timedelta(hours=1)
    frame.loc[len(frame)] = start + pd.Timedelta(days=1)
    opts = dict(data_dir=tmp_path, symbol="EURUSD", m1=frame)
    p = warmup.resolve(d, start, 30, variants=[{}, {"entry_hour": 20}], **opts)
    assert p.days > 270 and not p.warning
    opens, closes = bucket_bounds(frame.time, "D1")
    def count(days):
        return opens[(opens >= start - pd.Timedelta(days=days)) & (closes <= start)].nunique()
    assert count(p.days) == 200 and count(p.days - 1) == 199
    assert warmup.resolve(d, start, 400, **opts).days == 400
    assert warmup.resolve(tmp_path / "no_sheet", start, 30, **opts).days == 30


def test_no_future_or_incomplete_candle_for_missing_history(tmp_path):
    d = make_strategy(tmp_path, extra=DAILY)
    times = pd.to_datetime(["2023-12-28T23:00Z", "2023-12-29T13:00Z",
                            "2023-12-29T23:00Z", "2024-01-02T18:00Z"])
    p = warmup.resolve(d, "2023-12-30", 30, data_dir=tmp_path, symbol="EURUSD",
                       m1=pd.DataFrame({"time": times}))
    assert "D1 缺 79 根" in p.warning and p.days == 30
    p = warmup.resolve(d, "2024-01-01", 30, data_dir=tmp_path, symbol="EURUSD")
    assert "D1 缺 80 根" in p.warning and "M1 缺 1 根" in p.warning


def test_yearly_delta_rechecks_missing_without_reading_next_year(tmp_path):
    d = make_strategy(tmp_path, extra=DAILY)
    frame = days_frame().tail(158)
    root = save_times(tmp_path, frame)
    (root / "2024.parquet").write_bytes(b"must not read")
    def plan():
        return warmup.resolve(d, "2024-01-01", 30, data_dir=tmp_path, symbol="EURUSD")
    assert "D1 缺 1 根" in plan().warning
    delta = store.delta_dir(tmp_path, "EURUSD")
    delta.mkdir(parents=True)
    days_frame().iloc[-160:-157].to_parquet(delta / "2023-09.parquet", index=False)
    assert not plan().missing


def test_replay_pins_only_unchanged_frozen_verification(tmp_path):
    d = make_strategy(tmp_path, extra=DAILY)
    start, end = (pd.Timestamp(v, tz="UTC") for v in ("2024-01-01", "2024-01-05"))
    frame = days_frame()
    frame.loc[len(frame)] = start
    fz = d / "凍結.json"
    data = json.loads(fz.read_text())
    old_warm = start - pd.Timedelta(days=30)
    data["current"].update(trades_sha256="a" * 64, data_range={
        "start": start.isoformat(), "end": end.isoformat(), "warmup_from": old_warm.isoformat()})
    fz.write_text(json.dumps(data))
    opts = dict(m1=frame, segments=SEGS)
    assert verify.prepare(d, start, end, **opts).warm < old_warm
    replay = verify.prepare(d, start, end, replay_frozen=True, **opts)
    assert replay.warm == old_warm and "重現凍結" in replay.warmup_warning
    assert verify.prepare(d, start, end + pd.Timedelta(days=1), replay_frozen=True, **opts).warm < old_warm
    with (d / "strategy.py").open("a") as stream:
        stream.write("\n")
    assert verify.prepare(d, start, end, replay_frozen=True, **opts).warm < old_warm


def test_worker_grid_and_screen_authorization_use_derived_window(tmp_path):
    d = make_strategy(tmp_path / "strategies", extra=DAILY)
    data = tmp_path / "data"
    save_times(data, days_frame())
    app = App(tmp_path / "runs", data, SEGS, config.symbols(), {}, strategies_dir=d.parent)
    jobs = JobManager(app)
    queue = Optimizer(jobs)
    queue._ensure_thread = lambda: None
    try:
        batch = queue.submit(d.name, {"mode": "manual", "values": {"entry_hour": [20]},
                                      "start": "2024-01-01", "end": "2024-02-01"})
        stored = json.loads((queue.root / batch["id"] / "batch.json").read_text())
        days = {case["request"]["warmup_days"] for case in stored["cases"]}
        assert len(days) == 1 and min(days) > 270
    finally:
        queue.close()
        jobs.shutdown()
    target = core.load_target(d)
    ctx = core.make_ctx(cfg=CFG, segments=SEGS, data_dir=data, workers=1)
    ctx.screen_authorization = {"warmup_days": 30}
    spec = core._spec(ctx, target, "tune", {"entry_hour": 20}, "data", None, 0, "test")
    assert spec.warmup_days == spec.screen_authorization["warmup_days"] == min(days)
    assert ctx.screen_authorization["warmup_days"] == 30
    ctx.warmup_days = 0
    assert not core._spec(ctx, target, "tune", {}, "data", None, 0, "no prehistory").warmup_days


def test_rerun_preview_pins_and_discloses_expanded_lookback(tmp_path):
    from fx.strategies.loader import load_class
    from fx.web.jobs import build_rerun_preview, rerun_audit_from_preview

    d = make_strategy(tmp_path / "strategies", extra=DAILY)
    factory = load_class(d)
    app = App(tmp_path / "runs", tmp_path / "data", SEGS, config.symbols(),
              {d.name: factory}, strategies_dir=d.parent)
    old = app.runs_dir / "prior"
    old.mkdir(parents=True)
    (old / "params.json").write_text(json.dumps({
        "strategy_key": d.name, "strategy_params": factory().params, "symbol": "EURUSD", "timeframe": "H1",
        "start": "2024-01-01", "end": "2024-02-01", "warmup_from": "2023-12-02", "cost_model": "data",
        "initial_balance": 10000, "sizing": "fixed", "lots": 1.0}))
    missing = build_rerun_preview(app, "prior", {})
    assert "歷史不足" in rerun_audit_from_preview("prior", missing)["warmup_warning"]
    save_times(app.data_dir, days_frame())
    preview = build_rerun_preview(app, "prior", {"params": {"entry_hour": 20}})
    row = next(r for r in preview["rows"] if r["field"] == "warmup")
    assert row["original"] == 30 and not row["inherited"] and row["status"] == "changed"
    assert row["new"] == preview["request"]["warmup_days"] > 270
    assert "延長" in preview["summary"] and preview["fingerprint"] != missing["fingerprint"]
