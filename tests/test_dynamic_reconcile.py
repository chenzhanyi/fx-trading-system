"""動態品種從普通心跳到補發收據，以及移除設定後的殘留窗口。"""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from fx.bridge import collection
from fx.bridge.receiver import BridgeConfig, Receiver
from fx.operations import bridge_reconcile
from tests.test_bridge_receiver import OFF, SYMS, bar, bars_pkt, env, post, ts

NOW = ts("2026-12-16 14:30")
SOURCE = "windows-office"
BROKER = "GBPUSD.m"


@pytest.fixture
def receiver(tmp_path):
    data = tmp_path / "data"
    rec = Receiver(BridgeConfig(symbol_map={"EURUSD": "EURUSD"}), SYMS,
                   tmp_path / "live", tmp_path / "state.json", hist_data_dir=data,
                   now=lambda: NOW, workstation=SOURCE)
    collection.set_symbol(data, "GBPUSD", enabled=True, broker_symbol=BROKER)
    # 分包傳送，避免把缺少的兩分鐘宣告成來源無報價。
    for minutes in (range(32, 3, -1), [1]):
        packet = bars_pkt([bar(NOW - 60 * m) for m in minutes], NOW, sym=BROKER)
        status, result = post(rec, "bars", packet)
        assert status == 200 and result["added"] == len(minutes)
    return rec


def test_dynamic_reconcile_heartbeat_and_backfill(receiver, monkeypatch):
    heartbeat = {**env(NOW + OFF, NOW), "connected": True, "queue": 0, "dropped": 0,
                 "symbols": [{"sym": BROKER, "tick": NOW + OFF, "bid": 1.1, "spread": 8}]}
    assert post(receiver, "heartbeat", heartbeat)[0] == 200
    receiver.write_state(force=True)
    at = pd.Timestamp(NOW, unit="s", tz="UTC")
    monkeypatch.setattr(bridge_reconcile, "time", SimpleNamespace(time=receiver.now))
    monkeypatch.setattr(bridge_reconcile, "_now", at.isoformat)
    with patch.object(pd.Timestamp, "now", return_value=at):
        request = bridge_reconcile.request_for_source(receiver.state_path, SOURCE)
    assert request["state"] == "requested"
    assert [target["symbol"] for target in request["targets"]] == ["GBPUSD"]
    status, reply = post(receiver, "heartbeat", heartbeat)
    assert status == 200 and BROKER in reply["need"]
    root = bridge_reconcile.reconcile_root(receiver.state_path)
    receipt = root / "receipts" / f"{request['request_id']}.json"
    assert json.loads(receipt.read_text())["state"] == "awaiting_ea_bars"

    for minute, expected in [(3, "partial"), (2, "completed")]:
        packet = bars_pkt([bar(NOW - minute * 60, live=False)], NOW, sym=BROKER)
        status, reply = post(receiver, "bars", packet)
        assert status == 200 and reply["added"] == 1
        saved = json.loads(receipt.read_text())
        assert saved["state"] == expected
        target, = saved["targets_accepted"]
        assert target["expected_open_minutes"] == 2
        assert target["received_open_minutes"] == 4 - minute
        assert target["contiguous_complete"] == (expected == "completed")


@pytest.mark.parametrize("remove", [False, True])
def test_disabled_symbol_retains_gap_and_history_checks(receiver, remove):
    history = receiver.hist_data_dir / "m1" / "GBPUSD" / "2026.parquet"
    history.parent.mkdir(parents=True)
    receiver.store.read(SOURCE, "GBPUSD").to_parquet(history)
    if remove:
        receiver.collection_path.unlink()
    else:
        collection.set_symbol(receiver.hist_data_dir, "GBPUSD", enabled=False)

    assert receiver._map(BROKER) is None
    assert receiver._gap_runs(SOURCE, "GBPUSD", NOW) == [(NOW - 180, NOW - 60)]
    receiver.periodic()
    saved = json.loads(receiver.state_path.read_text())
    check = saved["sources"][SOURCE]["symbols"]["GBPUSD"]["history_check"]
    assert check["compared"] == 30 and check["median_diff_pips"] == 0


def test_invalid_static_session_cannot_complete_catalog_receipt(receiver):
    # 不能因目錄內有預設時段，就忽略使用者明確覆寫但無法解析的設定。
    receiver.symbols = {**SYMS, "GBPUSD": {"session": {"week_close": "invalid"}}}
    root = bridge_reconcile.reconcile_root(receiver.state_path)
    receipt = root / "receipts" / "invalid-session.json"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    target = {"symbol": "GBPUSD", "start": "2026-12-16T14:29:00Z", "end": "2026-12-16T14:30:00Z"}
    receipt.write_text(json.dumps({"request_id": receipt.stem, "source_id": SOURCE,
                                   "state": "awaiting_ea_bars", "targets_accepted": [target]}))
    bridge_reconcile.observe_backfill(receiver, SOURCE, "GBPUSD", 0, 1, [])
    assert json.loads(receipt.read_text())["state"] == "awaiting_ea_bars"
