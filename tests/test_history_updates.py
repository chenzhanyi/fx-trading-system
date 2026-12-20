import hashlib
import threading
from types import SimpleNamespace

import pandas as pd
import pytest

from conftest import make_m1
from fx.backtest.ledger import fingerprint_m1_parquet, M1Fingerprint
from fx.data import config, derived, oanda, store
from fx.data.history_catalog import catalog
from fx.data.resample import resample
from fx.operations.history_updates import HistoryUpdates, selection, gap_frame, publish
from fx.web.bars import BarStore
from fx.web.console import DataInventory, QualityJob
from fx.web import market_cache
from test_oanda import FakeClient, _series


def _service(root):
    specs = catalog(root, {"EURUSD": config.symbol("EURUSD")})
    q = QualityJob(root, specs, {}, 30, root / "quality.json")
    return HistoryUpdates(SimpleNamespace(app=SimpleNamespace(data_dir=root), history_symbols=specs, quality=q,
                                          settings={"oanda": {"start": "2024-01-01", "page_size": 3}}))


def test_disable_during_fetch_and_reenable_drops_inflight_request(tmp_path):
    store.m1_dir(tmp_path, "USDCHF").mkdir(parents=True)
    h = _service(tmp_path)
    first = selection(tmp_path, h.symbols)
    assert first["EURUSD"]["enabled"] and not first["USDCHF"]["enabled"]
    h.toggle("USDCHF", True)
    h.toggle("EURUSD", False)
    h.toggle("EURUSD", True)
    assert publish(tmp_path, "EURUSD", h.symbols["EURUSD"], first["EURUSD"]["version"],
                   oanda.parse_candles({"candles": _series(3)})) == 0
    assert not store.m1_files(tmp_path, "EURUSD")
    assert _service(tmp_path).snapshot()["symbols"]["USDCHF"]["enabled"]
    for name, value in [("BAD", True), ("EURUSD", 1), ("../../EURUSD", False)]:
        with pytest.raises(ValueError):
            h.toggle(name, value)


def test_one_page_at_a_time_resume_without_touching_base(tmp_path):
    h = _service(tmp_path)
    client = FakeClient(_series(9))
    spec = selection(tmp_path, h.symbols)["EURUSD"]
    assert h.step(client, "EURUSD", spec) == (True, 3)
    h.toggle("EURUSD", False)
    off = selection(tmp_path, h.symbols)["EURUSD"]
    assert h.step(client, "EURUSD", off) == (False, 0)
    h = _service(tmp_path)
    h.toggle("EURUSD", True)
    spec = selection(tmp_path, h.symbols)["EURUSD"]
    assert h.step(client, "EURUSD", spec) == (True, 3)
    assert h.step(client, "EURUSD", spec) == (False, 2)
    assert h.step(client, "EURUSD", spec) == (False, 0)
    df = store.read_m1(tmp_path, "EURUSD")
    assert len(df) == 8 and df.time.is_unique and not store.m1_dir(tmp_path, "EURUSD").exists()
    assert client.calls[1] == pd.Timestamp("2024-01-02T10:03Z")


def test_overlay_year_boundary_derivatives_cache_and_fingerprint(tmp_path, monkeypatch):
    sym = "EURUSD"
    t = pd.date_range("2023-12-31 22:00", periods=127, freq="min", tz="UTC")
    raw = make_m1(t)
    store.merge_write(tmp_path, sym, raw.iloc[:119].drop(index=2))
    derived.build(tmp_path, sym)
    snapshots = {p: hashlib.sha256(p.read_bytes()).digest() for p in tmp_path.rglob("*.parquet")}
    view = BarStore(tmp_path)
    assert len(view._load_year("M1", sym, 2023)["t"]) == 118
    extra = raw.iloc[[1, 2, *range(119, len(raw))]].copy()
    extra.loc[1, "bid_close"] = 777
    extra["source"] = "oanda"
    assert store.append_missing(tmp_path, sym, extra) == 9
    assert store.append_missing(tmp_path, sym, extra) == 0
    merged = store.read_m1(tmp_path, sym)
    assert len(merged) == len(raw) and merged.time.is_monotonic_increasing
    assert merged.loc[1, "bid_close"] == raw.loc[1, "bid_close"]
    assert len(view._load_year("M1", sym, 2023)["t"]) == 120
    assert len(view._load_year("M1", sym, 2024)["t"]) == 7
    for tf in ("M5", "H4", "D1"):
        full = resample(merged, tf)
        first = full[full.open_time.dt.year == 2023].reset_index(drop=True)
        pd.testing.assert_frame_equal(derived.read_year(tmp_path, sym, tf, 2023), first)
    inv = DataInventory(tmp_path, {sym: {}}, {}).summary()[sym]
    assert inv["M1"]["rows"] == 127 and inv["D1"]["rows"] == 1 and not inv["D1"]["bad_files"]
    fp = M1Fingerprint()
    fp.update(merged)
    assert fingerprint_m1_parquet(tmp_path, sym, t[0], t[-1] + pd.Timedelta(minutes=1)) == fp.result()
    monkeypatch.setattr(config, "ROOT", tmp_path)
    window = (t[0], t[-1] + pd.Timedelta(minutes=1))
    objects = market_cache.market_objects(tmp_path, sym, *window, window, threading.Event())
    assert sum(len(pd.read_parquet(o.path)) for o in objects) == len(merged)
    assert all(hashlib.sha256(p.read_bytes()).digest() == digest for p, digest in snapshots.items())


def test_scan_repair_verify_and_replay(tmp_path):
    h = _service(tmp_path)
    all_rows = _series(43, incomplete_last=False)
    client = FakeClient(all_rows)
    frame = oanda.parse_candles({"candles": all_rows})
    sym = "EURUSD"
    store.merge_write(tmp_path, sym, frame.iloc[[0, -1]])
    q = h.console.quality
    q.trigger()
    q.wait(15)
    assert h._plan() and len(h.plans[sym]) == 1
    row, item = selection(tmp_path, h.symbols)[sym], h.plans[sym][0]
    assert h.step(client, sym, row, item) == (False, 41)
    assert h.step(client, sym, row, item) == (False, 0)
    stats = q.compute()["symbols"][sym]
    assert stats["summary"]["gaps"] == 0 and not stats["issues"]
    assert len(store.read_m1(tmp_path, sym)) == 43
    assert h.snapshot()["symbols"][sym]["repairs"][0]["remaining"] == 0


def test_repair_drops_closed_minutes_and_rejects_invalid_response():
    spec = config.symbol("EURUSD")
    client = FakeClient([])
    closed = {"start": "2024-12-25T00:00Z", "end": "2024-12-25T12:00Z"}
    assert gap_frame(client, "EURUSD", spec, closed)[0].empty and not client.calls
    invalid = _series(3)
    invalid[0]["ask"]["l"] = "-1"
    with pytest.raises(ValueError):
        gap_frame(FakeClient(invalid), "EURUSD", spec,
                  {"start": "2024-01-02T10:00Z", "end": "2024-01-02T10:02Z"})


def test_partially_repaired_ranges_survive_restart_without_overlapping_requests(tmp_path):
    import json
    h = _service(tmp_path)
    s = "EURUSD"
    issue = {"start": "2024-01-02T10:00:00+00:00", "end": "2024-01-02T10:40:00+00:00"}
    h.plans[s] = [issue]
    row = selection(tmp_path, h.symbols)[s]
    assert h.step(FakeClient(_series(5, incomplete_last=False)), s, row, h._pending(s, 0)) == (False, 5)
    h = _service(tmp_path)
    h.plans[s] = [dict(issue, start="2024-01-02T10:05:00+00:00")]
    assert h._pending(s, 0) is None
    h.plans[s] = []
    path = h.root / "repairs" / "EURUSD.json"
    obj = json.loads(path.read_text())
    next(iter(obj.values()))["checked"] = "2024-01-02T11:00:00+00:00"
    path.write_text(json.dumps(obj))
    assert h._pending(s, 0) == issue
    assert h.step(FakeClient(_series(41, incomplete_last=False)), s, row, h._pending(s, 0)) == (False, 36)
    assert h._pending(s, 0) is None
    assert [r["added"] for r in h.snapshot()["symbols"][s]["repairs"]] == [41]


def test_oanda_auth_error_reloads_local_key_on_scheduled_retry(tmp_path, monkeypatch):
    owner, reader = _service(tmp_path), _service(tmp_path)
    owner.console.settings["oanda"]["base_url"] = "https://example.invalid"
    keys = iter(["old-secret", "new-secret"])
    monkeypatch.setattr(config, "oanda_key", lambda: next(keys))
    seen = []

    def candles(client, instrument, start, count):
        seen.append(client.session.headers["Authorization"])
        if len(seen) == 1:
            raise oanda.OandaAuthError("private response")
        return {"candles": []}

    monkeypatch.setattr(oanda.Client, "candles", candles)
    owner._tick()
    owner._heartbeat()
    status = reader.snapshot()
    assert status["oanda"] == "error" and status["oanda_auth_failed"]
    assert status["symbols"]["EURUSD"]["state"] == "retry"
    raw = (owner.root / "status.json").read_text()
    assert "secret" not in raw and "private" not in raw
    owner.due.clear()
    owner._tick()
    owner._heartbeat()
    assert seen == ["Bearer old-secret", "Bearer new-secret"]
    assert reader.snapshot()["oanda"] == "normal"
    assert not reader.snapshot()["oanda_auth_failed"]
    assert not store.m1_files(tmp_path, "EURUSD")


def test_owner_heartbeat_is_cross_process_and_old_settings_cannot_mask_toggle(tmp_path):
    owner, other = _service(tmp_path), _service(tmp_path)
    assert not other.snapshot()["running"]
    owner.step(FakeClient(_series(2)), "EURUSD", selection(tmp_path, owner.symbols)["EURUSD"])
    owner._heartbeat()
    assert other.snapshot()["oanda"] == "normal"
    assert other.snapshot()["symbols"]["EURUSD"]["state"] == "watching"
    other.toggle("EURUSD", False)
    assert owner.snapshot()["symbols"]["EURUSD"]["state"] == "offline"
    other.toggle("EURUSD", True)
    assert other.snapshot()["symbols"]["EURUSD"]["state"] == "queued"
    owner.stop.set()
    owner._heartbeat()
    assert not other.snapshot()["running"] and other.snapshot()["oanda"] == "unknown"


def test_public_fxcm_cross_week_and_split_week_files(monkeypatch):
    import gzip
    from fx.operations import history_updates as hu

    def gz_csv(timestamps):
        lines = ["DateTime,BidOpen,BidHigh,BidLow,BidClose,AskOpen,AskHigh,AskLow,AskClose"]
        for ts in timestamps:
            dt = ts.strftime("%m/%d/%Y %H:%M:%S.000")
            lines.append(f"{dt},1.1000,1.1005,1.0995,1.1002,1.1001,1.1006,1.0996,1.1003")
        return gzip.compress(("\n".join(lines) + "\n").encode("utf-8"))

    # 2023-07-07 (週五 %U=27) 與 2023-07-10 (週一 %U=28)，FXCM 週號為 %U + 1（28 與 29）
    prev_w = pd.date_range("2023-06-30 10:00", periods=2, freq="min", tz="UTC")
    fri = pd.date_range("2023-07-07 10:00", periods=3, freq="min", tz="UTC")
    mon = pd.date_range("2023-07-10 10:00", periods=3, freq="min", tz="UTC")
    payloads = {
        "https://candledata.fxcorporate.com/m1/EURUSD/2023/27.csv.gz": gz_csv(prev_w),
        "https://candledata.fxcorporate.com/m1/EURUSD/2023/28.csv.gz": gz_csv(fri),
        "https://candledata.fxcorporate.com/m1/EURUSD/2023/29.csv.gz": gz_csv(mon),
    }

    class FakeResp:
        def __init__(self, content):
            self.status_code = 404 if content is None else 200
            self.content = content or b""

        def raise_for_status(self):
            assert self.status_code == 200

    monkeypatch.setattr(hu.requests, "get", lambda url, timeout=10: FakeResp(payloads.get(url)))
    grid = fri.append(mon)
    out = hu.public_fxcm("EURUSD", grid)
    assert list(out["time"]) == list(grid)
    assert set(out["source"]) == {"fxcm-public"}

    # 同一 %U 內的分鐘分散在兩個連續編號檔時也不得提前 break 漏補後半段
    split_a = pd.date_range("2023-07-17 08:00", periods=2, freq="min", tz="UTC")
    split_b = pd.date_range("2023-07-18 08:00", periods=2, freq="min", tz="UTC")
    week_num = int(split_a[0].strftime("%U"))
    payloads[f"https://candledata.fxcorporate.com/m1/EURUSD/2023/{week_num}.csv.gz"] = gz_csv(split_a)
    payloads[f"https://candledata.fxcorporate.com/m1/EURUSD/2023/{week_num + 1}.csv.gz"] = gz_csv(split_b)
    split_grid = split_a.append(split_b)
    split_out = hu.public_fxcm("EURUSD", split_grid)
    assert list(split_out["time"]) == list(split_grid)


def test_derived_read_year_deduplicates_next_year_january_overlap(tmp_path):
    sym = "EURUSD"
    t23 = pd.date_range("2023-12-31 22:00", periods=120, freq="min", tz="UTC")
    t24_base = pd.date_range("2024-01-01 00:00", periods=4, freq="min", tz="UTC")
    t24_extra = pd.date_range("2024-01-01 00:04", periods=2, freq="min", tz="UTC")

    base_df = make_m1(t23.append(t24_base))
    base_df["volume"] = 10.0
    base_df["source"] = "fxcm"
    store.merge_write(tmp_path, sym, base_df)
    derived.build(tmp_path, sym)

    # 模擬歷史增量檔與更新後的年度底檔在 1 月 1 日有重疊分鐘
    delta_df = make_m1(t24_base[:2].append(t24_extra))
    delta_df["volume"] = 99.0
    delta_df["source"] = "oanda"
    delta_path = store.delta_dir(tmp_path, sym) / "2024-01.parquet"
    delta_path.parent.mkdir(parents=True, exist_ok=True)
    store.normalize(delta_df).to_parquet(delta_path, index=False)

    merged = store.read_m1(tmp_path, sym)
    for tf in ("H4", "D1"):
        expected = resample(merged, tf)
        expected = expected[expected.open_time.dt.year == 2023].reset_index(drop=True)
        got = derived.read_year(tmp_path, sym, tf, 2023)
        pd.testing.assert_frame_equal(got, expected)
        # 沒有未重疊增量分鐘時（純重疊）來源也不應被誤標為 mixed
        meta = derived.read_year(tmp_path, sym, tf, 2023, columns=["open_time", "source"])
        pd.testing.assert_frame_equal(meta, expected[["open_time", "source"]])

    # 換成完全重疊的 2024-01 增量檔：所有分鐘都應以底檔 fxcm 為準，不可出現 mixed 或雙倍量
    overlap_only = make_m1(t24_base[:2])
    overlap_only["volume"] = 99.0
    overlap_only["source"] = "oanda"
    store.normalize(overlap_only).to_parquet(delta_path, index=False)
    for tf in ("H4", "D1"):
        got = derived.read_year(tmp_path, sym, tf, 2023)
        assert list(got["source"]) == ["fxcm"]
        assert got["volume"].sum() == pytest.approx(len(t23) * 10.0 + len(t24_base) * 10.0)
        meta = derived.read_year(tmp_path, sym, tf, 2023, columns=["open_time", "source"])
        assert list(meta["source"]) == ["fxcm"]
