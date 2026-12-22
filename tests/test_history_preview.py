import json
from types import SimpleNamespace

import pandas as pd
import pytest

from fx.bridge.livestore import LiveStore, source_id
from fx.data import config, store
from fx.master.store import MasterStore, normalize
from fx.web.history_preview import history_bars

T = pd.Timestamp("2027-01-01T00:00Z")
M = pd.Timedelta(minutes=1)


@pytest.fixture
def console(tmp_path, monkeypatch):
    # conftest 全域隔離了主 K 目錄，這組預覽案例要讀取各自建立的測試日檔。
    monkeypatch.setenv("FX_MASTER_DIR", str(tmp_path / "master"))
    spec = {"digits": 5, "pip_size": 0.0001}
    return SimpleNamespace(app=SimpleNamespace(data_dir=tmp_path), live_dir=tmp_path / "live",
                           history_symbols={"EURUSD": spec, "GBPUSD": spec},
                           settings={"bridge": {"source_workstations": {"broker": "windows-office",
                                                                          "other": "windows-mt4"}}})


def row(minute, value, **kwargs):
    time = T + minute * M
    prices = {c: value + (0.0001 if c.startswith("ask") else 0) for c in store.PRICE_COLS}
    return {**prices, "time": time, "source": "oanda", "volume": 2, "digits": 5,
            "backfill": False, "offset_from": "bar", "ask_rule": "live_avg", "recv_time": time + M, **kwargs}


@pytest.mark.parametrize("spec, expected", [({"digits": 0}, 0), ({"digits": 3}, 3), ({"digits": None}, 5), ({}, 5)])
def test_preview_digits_default_only_when_missing(console, spec, expected):
    console.history_symbols["EURUSD"] = spec
    assert history_bars(console, "EURUSD", now=T + M)["digits"] == expected


def test_preview_resolves_project_data_symlink_but_keeps_other_roots_isolated(console, tmp_path, monkeypatch):
    project, physical, published = tmp_path / "project", tmp_path / "storage", tmp_path / "published"
    project.mkdir()
    physical.mkdir()
    (project / "data").symlink_to(physical, target_is_directory=True)
    monkeypatch.setattr(config, "ROOT", project)
    monkeypatch.delenv("FX_MASTER_DIR")
    monkeypatch.setattr("fx.web.history_preview.master_dir", lambda settings: published)
    folder = MasterStore(published).day_dir("EURUSD")
    folder.mkdir(parents=True)
    normalize(pd.DataFrame([row(0, 1.4, kind="bar", source="windows-mt4", ask_provenance="source",
                                master_basis="fallback_after_grace", master_flags="")])).to_parquet(folder / "2027-01-01.parquet")
    console.app.data_dir = physical
    assert [b["open"] for b in history_bars(console, "EURUSD", now=T + M)["bars"]] == [1.4]
    console.app.data_dir = tmp_path / "restored"
    assert not history_bars(console, "EURUSD", now=T + M)["bars"]


@pytest.mark.parametrize("symbol", ["EURUSD", "GBPUSD"])
def test_preview_only_and_oanda_arrival(console, symbol):
    root = console.app.data_dir
    live = LiveStore(console.live_dir)
    store.merge_write(root, symbol, pd.DataFrame([row(-1, 1.11)]))
    live.write("windows-office", symbol, pd.DataFrame([row(-1, 1.2), row(0, 1.3), row(1, 1.4)]))
    live.write("windows-mt4", symbol, pd.DataFrame([row(0, 1.31)]))
    now = T + M + pd.Timedelta(seconds=3)
    view = history_bars(console, symbol, now=now)
    json.dumps(view, allow_nan=False)
    assert not view["partial"]
    assert [b["source"] for b in view["bars"]] == ["oanda", "windows-office"]
    assert [b["close"] for b in view["bars"]] == [1.11, 1.3]
    assert [b["provisional"] for b in view["bars"]] == [False, True]
    assert store.read_m1(root, symbol).bid_close.tolist() == [1.11]
    store.append_missing(root, symbol, pd.DataFrame([row(0, 1.25)]))
    after = history_bars(console, symbol, now=now)
    assert [b["close"] for b in after["bars"]] == [1.11, 1.25]
    assert not any(b["provisional"] for b in after["bars"])
    assert live.read("windows-office", symbol).bid_close.tolist() == [1.2, 1.3, 1.4]


def test_master_and_untrusted_minutes(console):
    live = LiveStore(console.live_dir)
    live.write("sim-broker-demo", "EURUSD", pd.DataFrame([row(-1, 1.2)]))
    live.write("windows-office", "EURUSD", pd.DataFrame([
        row(0, 1.15), row(1, 1.2, offset_from="unknown"), row(2, 1.22, backfill=True),
        row(3, 1.25, bid_high=0.9), row(4, 1.26, ask_rule="missing_prior_session_spread")]))
    folder = MasterStore(console.app.data_dir / "master").day_dir("EURUSD")
    folder.mkdir(parents=True)
    normalize(pd.DataFrame([row(0, 1.4, kind="bar", source="windows-mt4", ask_provenance="source",
                                master_basis="fallback_after_grace", master_flags="")])).to_parquet(folder / "2027-01-01.parquet")
    view = history_bars(console, "EURUSD", now=T + 6 * M)
    assert view["partial"]
    assert [b["open"] for b in view["bars"]] == [1.4]


def test_weekend_disconnect_and_bounds(console):
    live = LiveStore(console.live_dir)
    live.write("windows-office", "GBPUSD", pd.DataFrame([row(0, 1.23)]))
    folder = console.live_dir / "windows-mt4/GBPUSD/m1/day"
    folder.mkdir(parents=True)
    (folder / "2027-01-01.parquet").write_bytes(b"broken")
    now = T + pd.Timedelta(days=2)
    view = history_bars(console, "GBPUSD", now=now)
    assert view["partial"] and len(view["bars"]) == 1
    assert view["end"] == int((T + M).timestamp()) == view["start"] + 86400
    assert not history_bars(console, "GBPUSD", end=int(T.timestamp()), now=now)["bars"]
    assert not history_bars(console, "GBPUSD", now=now + pd.Timedelta(days=6))["bars"]
    with pytest.raises(ValueError):
        history_bars(console, "../EURUSD", now=now)


def test_broken_master_and_delta_keep_other_sources(console):
    root = console.app.data_dir
    store.merge_write(root, "EURUSD", pd.DataFrame([row(0, 1.15)]))
    delta = store.delta_dir(root, "EURUSD")
    delta.mkdir(parents=True)
    (delta / "2027-01.parquet").write_bytes(b"broken")
    folder = MasterStore(root / "master").day_dir("EURUSD")
    folder.mkdir(parents=True)
    (folder / "2027-01-01.parquet").write_bytes(b"broken")
    LiveStore(console.live_dir).write("windows-office", "EURUSD", pd.DataFrame([row(1, 1.23)]))
    view = history_bars(console, "EURUSD", now=T + 2 * M)
    assert view["partial"]
    assert [b["close"] for b in view["bars"]] == [1.15, 1.23]


def test_registered_terminals_after_weekend_and_sim_identity(console):
    live = LiveStore(console.live_dir)
    console.settings["bridge"]["source_workstations"] = {
        "fxcm-usdreal03": "windows-office", "fxcm-usddemo02": "windows-mt4"}
    console.bridge_state = console.app.data_dir / "receiver.json"
    console.bridge_state.write_text(json.dumps({"sources": {"windows-office": {"ea": "sim-1.0"}}}))
    live.write("windows-office", "GBPUSD", pd.DataFrame([row(1, 1.15)]))
    live.write("unregistered", "GBPUSD", pd.DataFrame([row(2, 1.15)]))
    live.write("windows-office-i-abcdef123456", "GBPUSD", pd.DataFrame([row(0, 1.25)]))
    live.write("windows-mt4-i-abcdef123456", "GBPUSD", pd.DataFrame([row(0, 1.26)]))
    store.merge_write(console.app.data_dir, "GBPUSD", pd.DataFrame([row(-3600, 1.3)]))
    view = history_bars(console, "GBPUSD", now=T + 5 * M)
    assert [b["close"] for b in view["bars"]] == [1.25]
    assert view["end"] == int((T + M).timestamp())


def test_rejected_master_not_replaced_by_raw(console):
    live = LiveStore(console.live_dir)
    live.write("windows-office", "EURUSD", pd.DataFrame([row(i, 1.2) for i in range(3)]))
    folder = MasterStore(console.app.data_dir / "master").day_dir("EURUSD")
    folder.mkdir(parents=True)
    rows = [row(0, 1.3, kind="bar", source="windows-office", ask_provenance="source",
                master_basis="estimated_ask"), row(1, 1.3, kind="empty")]
    normalize(pd.DataFrame(rows)).to_parquet(folder / "2027-01-01.parquet")
    view = history_bars(console, "EURUSD", now=T + 3 * M)
    assert view["partial"]
    assert [b["time"] for b in view["bars"]] == [int((T + 2 * M).timestamp())]


def test_registered_terminal_switch_and_pull_host_without_account_mapping(console):
    console.settings = {"bridge": {"terminal_workstations": {"desk": "windows-mt4"}},
                        "edge": {"pull": {"hosts": {"windows-office": {}}}}}
    console.bridge_state = console.app.data_dir / "receiver.json"
    sid = source_id("Changed-Broker", "desk")
    info = {sid: {"instance": "desk", "server": "Changed-Broker"}}
    console.bridge_state.write_text(json.dumps({"sources": info}))
    live = LiveStore(console.live_dir)
    live.write(sid, "GBPUSD", pd.DataFrame([row(0, 1.23)]))
    live.write("windows-office", "GBPUSD", pd.DataFrame([row(1, 1.24)]))
    live.write("unregistered", "GBPUSD", pd.DataFrame([row(2, 1.25)]))

    def sources():
        result = history_bars(console, "GBPUSD", now=T + 3 * M)
        return [bar["source"] for bar in result["bars"]]

    assert sources() == [sid, "windows-office"]
    info[sid]["instance"] = "wrong-terminal"
    console.bridge_state.write_text(json.dumps({"sources": info}))
    assert sources() == ["windows-office"]
    info[sid].update(instance="desk", simulated=True)
    console.bridge_state.write_text(json.dumps({"sources": info}))
    assert sources() == ["windows-office"]


def test_rejected_bar_outside_visible_day_does_not_make_new_view_partial(console):
    live = LiveStore(console.live_dir)
    live.write("windows-office", "GBPUSD", pd.DataFrame([row(-1700, 1.1, backfill=True), row(0, 1.23)]))
    view = history_bars(console, "GBPUSD", now=T + M)
    assert not view["partial"] and [b["close"] for b in view["bars"]] == [1.23]


@pytest.mark.parametrize(("minute", "partial"), [(-1440, False), (-1439, True), (1, True)])
def test_preview_warning_follows_visible_day_and_newer_rejections(console, minute, partial):
    live = LiveStore(console.live_dir)
    live.write("windows-office", "GBPUSD", pd.DataFrame([row(0, 1.23), row(minute, 1.2, backfill=True)]))
    view = history_bars(console, "GBPUSD", now=T + pd.Timedelta(days=2))
    assert view["end"] == int((T + M).timestamp())
    assert view["partial"] is partial
    assert [b["close"] for b in view["bars"]] == [1.23]
