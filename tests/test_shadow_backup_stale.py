"""Failover broker-empty proof when the backup source stops reporting (backup abstention).

Primary misses a minute and confirms it broker-empty. The backup must confirm too, unless the
minute lies after everything the backup has confirmed and closed backup_stale_seconds ago: then the
primary's proof alone admits the skip, recorded with basis "source_empty_primary_only".
"""
import json

import numpy as np
import pandas as pd
import pytest
import yaml

from fx.bridge.livestore import LiveStore
from fx.bridge.receiver import STATE_VERSION
from fx.shadow.feed import ContinuousLiveStore, load_routes

PRIMARY = "fxcm-usdreal03"
BACKUP = "fxcm-usddemo02"
SYMBOL = "EURUSD"
START = pd.Timestamp("2026-11-23T10:00:00Z")
STALE = 300


def minute(i):
    return START + pd.Timedelta(minutes=i)


def sec(i):
    return int(minute(i).timestamp())


def route(**changes):
    return {SYMBOL: {"mode": "failover", "enabled": True, "primary": PRIMARY, "backup": BACKUP,
                     "grace_seconds": 120, "backup_stale_seconds": STALE, "only_local": True, **changes}}


def bars(m1_factory, minutes, price, source):
    frame = m1_factory([minute(i) for i in minutes],
                       mids=[price + i * 0.0001 for i in range(len(minutes))], source=source)
    frame["ticks"] = frame.pop("volume")
    frame["backfill"] = False
    frame["recv_time"] = frame["time"] + pd.Timedelta(minutes=1)
    return frame


def write_state(path, primary_ranges, backup_ranges):
    sources = {PRIMARY: {"symbols": {SYMBOL: {"source_empty": primary_ranges}}}}
    if backup_ranges is not None:
        sources[BACKUP] = {"symbols": {SYMBOL: {"source_empty": backup_ranges}}}
    path.write_text(json.dumps({"version": STATE_VERSION, "sources": sources}), encoding="utf-8")


@pytest.fixture
def setup(tmp_path, m1_factory):
    from fx.backtest import CostModel, Sizing
    from fx.data import config
    from fx.shadow.runner import BrokerEmpty, Pipeline, register
    from test_shadow import frozen_strategy

    def make(primary_minutes=(0, 1, 3, 4, 5, 6, 7, 8, 9), invalid_primary=(), primary_ranges=None,
             backup_ranges=None, backup_minutes=(), stale=STALE):
        journal = register(tmp_path / "shadow", "stale-backup", frozen_strategy(tmp_path), PRIMARY,
                           symbols={SYMBOL: config.symbol(SYMBOL)}, cost=CostModel(),
                           sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                           warmup_days=0, now=START, simulated=True)
        store = LiveStore(tmp_path / "live")
        frames = [bars(m1_factory, list(primary_minutes), 1.1, PRIMARY)]
        if invalid_primary:
            bad = bars(m1_factory, list(invalid_primary), 1.1, PRIMARY)
            bad.loc[:, "ask_close"] = np.nan   # backfill row without a prior-session spread
            frames.append(bad)
        store.write(PRIMARY, SYMBOL, pd.concat(frames, ignore_index=True))
        if backup_minutes:
            store.write(BACKUP, SYMBOL, bars(m1_factory, list(backup_minutes), 1.2, BACKUP))
        feed = ContinuousLiveStore(store, {SYMBOL: {"session": config.symbol(SYMBOL)["session"]}},
                                   route(backup_stale_seconds=stale))
        state = tmp_path / "bridge.json"
        write_state(state, primary_ranges if primary_ranges is not None else [[sec(-60), sec(10)]],
                    backup_ranges)
        pipeline = Pipeline(journal, feed, delay_s=0, broker_empty=BrokerEmpty(state))
        return journal, feed, state, pipeline

    return make


def snap(journal):
    return journal.read_snapshot(limit=-1, replay=True)


def test_backup_alive_still_needs_both_proofs(setup):
    # The backup keeps confirming later minutes (its coverage runs past minute 2) but not minute 2.
    journal, _, _, pipeline = setup(backup_ranges=[[sec(-60), sec(2)], [sec(3), sec(10)]])
    try:
        pipeline.tick(now=minute(60))
        got = snap(journal)
        assert got["status"]["state"] == "gap" and got["status"]["gap"] == minute(2).isoformat()
        assert got["status"]["gap_reason"] == "waiting_backup"
        assert "gap_wait_until" not in got["status"]
        assert got["skips"] == []
        assert list(got["market"]["time"]) == [minute(0), minute(1)]
    finally:
        pipeline.close()


def test_stale_backup_abstains_and_primary_only_skip_is_recorded_and_replays(setup):
    from fx.shadow.runner import Pipeline, reconcile

    # Backup's confirmed coverage ends at minute 2; minute 2 closes at +3 min, +3 min + 300 s = +8 min.
    journal, feed, state, pipeline = setup(backup_ranges=[[sec(-60), sec(2)]])
    try:
        pipeline.tick(now=minute(8))
        got = snap(journal)
        assert got["status"]["gap"] is None and "gap_reason" not in got["status"]
        assert list(got["market"]["time"]) == [minute(i) for i in (0, 1, 3, 4, 5, 6, 7)]
        (skip,) = got["skips"]
        assert (skip["start"], skip["end"], skip["minutes"]) == (minute(2).isoformat(), minute(3).isoformat(), 1)
        assert skip["basis"] == "source_empty_primary_only"
        assert skip["authority_source"] == PRIMARY and skip["backup_source"] == BACKUP
        assert skip["backup_confirmed_until"] == minute(2).isoformat()
        assert skip["backup_stale_seconds"] == STALE
        assert got["status"]["broker_empty"]["primary_only_minutes"] == 1
    finally:
        pipeline.close()

    # Replay: restart rebuilds the same ledgers from the journal, the audit accepts the record,
    # and a later tick neither re-skips nor rewrites it.
    reopened = Pipeline(journal, feed, delay_s=0, broker_empty=pipeline.broker_empty)
    try:
        result = reconcile(journal)
        assert result["passed"] is True and result["checks"]["skips"] is True
        assert result["unrecorded_holes"] == 0
        reopened.tick(now=minute(11))
        again = snap(journal)
        assert again["skips"] == got["skips"]
        assert list(again["market"]["time"]) == [minute(i) for i in (0, 1, 3, 4, 5, 6, 7, 8, 9)]
    finally:
        reopened.close()


def test_threshold_not_elapsed_still_waits_then_skips(setup):
    journal, _, _, pipeline = setup(backup_ranges=[[sec(-60), sec(2)]])
    try:
        pipeline.tick(now=minute(8) - pd.Timedelta(seconds=1))
        waiting = snap(journal)
        assert waiting["status"]["state"] == "gap" and waiting["status"]["gap"] == minute(2).isoformat()
        assert waiting["status"]["gap_reason"] == "waiting_backup"
        assert waiting["status"]["gap_wait_until"] == minute(8).isoformat()
        assert waiting["skips"] == []

        pipeline.tick(now=minute(8))
        done = snap(journal)
        assert done["status"]["gap"] is None and "gap_reason" not in done["status"]
        assert [row["basis"] for row in done["skips"]] == ["source_empty_primary_only"]
    finally:
        pipeline.close()


def test_minute_inside_backup_coverage_keeps_intersection_basis(setup):
    # Minutes 2 and 3 missing. The backup confirms minute 2 and its coverage ends at minute 3:
    # minute 2 is a normal both-source skip, minute 3 the backup's abstention.
    journal, _, _, pipeline = setup(primary_minutes=(0, 1, 4, 5, 6, 7, 8, 9), backup_ranges=[[sec(-60), sec(3)]])
    try:
        pipeline.tick(now=minute(10))
        got = snap(journal)
        assert got["status"]["gap"] is None
        assert [(row["start"], row["end"], row["basis"]) for row in got["skips"]] == [
            (minute(2).isoformat(), minute(3).isoformat(), "source_empty"),
            (minute(3).isoformat(), minute(4).isoformat(), "source_empty_primary_only")]
        assert "backup_source" not in got["skips"][0]
        assert got["status"]["broker_empty"]["minutes"] == 2
        assert got["status"]["broker_empty"]["primary_only_minutes"] == 1
    finally:
        pipeline.close()


def test_primary_without_proof_is_not_skipped_even_if_backup_stale(setup):
    journal, _, _, pipeline = setup(primary_ranges=[[sec(3), sec(10)]], backup_ranges=[[sec(-60), sec(2)]])
    try:
        pipeline.tick(now=minute(60))
        got = snap(journal)
        assert got["status"]["gap"] == minute(2).isoformat() and got["skips"] == []
        assert got["status"]["gap_reason"] == "backup_stale"
    finally:
        pipeline.close()


def test_unreadable_backup_proof_fails_closed(setup):
    journal, _, _, pipeline = setup(backup_ranges=None)
    try:
        pipeline.tick(now=minute(60))
        got = snap(journal)
        assert got["status"]["gap"] == minute(2).isoformat() and got["skips"] == []
        assert got["status"]["gap_reason"] == "unconfirmed"
    finally:
        pipeline.close()


def test_invalid_primary_ask_still_blocks_and_reports_reason(setup):
    # EURUSD nightly case: the primary row exists but has no ask; the backup has no candidate.
    journal, _, _, pipeline = setup(primary_minutes=(0, 1, 3, 4, 5, 6, 7, 8, 9), invalid_primary=(2,),
                                    backup_ranges=[[sec(-60), sec(1)]])
    try:
        pipeline.tick(now=minute(60))
        got = snap(journal)
        assert got["status"]["state"] == "gap" and got["status"]["gap"] == minute(2).isoformat()
        assert got["status"]["gap_reason"] == "invalid_primary_quote"
        assert got["skips"] == []
        assert list(got["market"]["time"]) == [minute(0), minute(1)]
    finally:
        pipeline.close()


def test_failover_proof_ranges_and_coverage_end(tmp_path):
    from fx.shadow.runner import BrokerEmpty

    state = tmp_path / "bridge.json"
    write_state(state, [[sec(0), sec(20)]], [[sec(0), sec(5)], [sec(7), sec(9)]])
    proof = BrokerEmpty(state).failover_proof(PRIMARY, BACKUP, SYMBOL, now=minute(15), backup_stale_seconds=STALE)
    assert proof["both"] == [(sec(0), sec(5)), (sec(7), sec(9))]
    assert proof["backup_until"] == sec(9)
    # Primary-only part: from the backup's coverage end up to now - 300 s (minute 10).
    assert proof["ranges"] == [(sec(0), sec(5)), (sec(7), sec(9)), (sec(9), sec(10))]
    # Backup coverage holes before its end never fall back to the primary alone.
    assert not any(a <= sec(5) and sec(6) <= b for a, b in proof["ranges"])
    # Not yet stale at all: only the intersection remains.
    young = BrokerEmpty(state).failover_proof(PRIMARY, BACKUP, SYMBOL, now=minute(9), backup_stale_seconds=STALE)
    assert young["ranges"] == young["both"]
    # Either proof unreadable: fail closed.
    write_state(state, [[sec(0), sec(20)]], None)
    assert BrokerEmpty(state).failover_proof(PRIMARY, BACKUP, SYMBOL, now=minute(60), backup_stale_seconds=STALE) is None


@pytest.mark.parametrize("bad", [True, float("nan"), float("inf"), "1800", 60])
def test_route_rejects_invalid_backup_stale_seconds(tmp_path, bad):
    fields = {"mode": "failover", "enabled": True, "primary": PRIMARY, "backup": BACKUP,
              "grace_seconds": 120, "backup_stale_seconds": bad, "only_local": True}
    path = tmp_path / "routes.yaml"
    path.write_text(yaml.safe_dump({"schema_version": 1, "symbols": {SYMBOL: fields}}), encoding="utf-8")
    with pytest.raises(ValueError, match="backup_stale_seconds"):
        load_routes(path)


def test_default_backup_stale_seconds_when_omitted():
    from fx.shadow.runner import DEFAULT_BACKUP_STALE_SECONDS, backup_stale_seconds

    assert DEFAULT_BACKUP_STALE_SECONDS == 1800
    assert backup_stale_seconds({"grace_seconds": 120}) == 1800
    assert backup_stale_seconds(route()[SYMBOL]) == STALE


@pytest.mark.parametrize("backup_ranges, expect_gap", [([[sec(-60), sec(2)]], False),
                                                       ([[sec(-60), sec(2)], [sec(3), sec(10)]], True)])
def test_fx_next_lane_feed_uses_the_same_abstention(tmp_path, m1_factory, backup_ranges, expect_gap):
    from fx.data import config
    from fx.live.fx_next_lane import MarketFeed
    from fx.shadow.runner import BrokerEmpty

    store = LiveStore(tmp_path / "live")
    store.write(PRIMARY, SYMBOL, bars(m1_factory, [0, 1, 3, 4, 5, 6, 7, 8, 9], 1.1, PRIMARY))
    state = tmp_path / "bridge.json"
    write_state(state, [[sec(-60), sec(10)]], backup_ranges)
    feed = MarketFeed(ContinuousLiveStore(store, config.symbols(), route()), symbols=config.symbols(),
                      history_dir=tmp_path, broker_empty=BrokerEmpty(state), delay_s=0)
    got, gap, state_name = feed.admit(PRIMARY, SYMBOL, START, minute(60))
    if expect_gap:
        assert state_name == "gap" and gap == minute(2) and len(got) == 2
    else:
        assert gap is None and list(got["time"]) == [minute(i) for i in (0, 1, 3, 4, 5, 6, 7, 8, 9)]


@pytest.mark.parametrize("status, expected, absent", [
    ({"state": "gap", "gap": "2026-12-09T22:00:00Z", "gap_reason": "invalid_primary_quote"},
     "主來源這一分鐘的報價不完整（缺賣價）", None),
    ({"state": "gap", "gap": "2026-12-09T23:00:00Z", "gap_reason": "waiting_backup",
      "gap_wait_until": "2026-12-09T23:31:00Z"}, "起改憑主來源略過", None),
    ({"state": "current", "gap": None, "broker_empty": {"ranges": 1, "minutes": 3, "primary_only_minutes": 1}},
     "其中 1 分鐘因備援來源停止回報，僅憑主來源確認", "正等備援來源"),
])
def test_shadow_page_words_gap_reason(status, expected, absent):
    from m6_dom import run_dom

    row = {"config": {"id": "p1", "strategy": "s", "version": 1, "symbol": "EURUSD", "timeframe": "M15",
                      "source": PRIMARY, "initial_balance": 10000}, "status": status}
    run_dom("common.js", "shadow.js", code=r'''
FX.setTitle = () => {};
FX.get = async (path) => {
  if (path === "/api/shadow") return [ROW];
  if (path === "/api/shadow/_auto") return { total: { count: 0, cap: 1 } };
  if (path === "/api/projection/shadow") return { panels: {} };
  return null;
};
const view = FX.views.shadow(main);
await flush();
assert.match(text(main), new RegExp(EXPECTED));
if (ABSENT) assert.doesNotMatch(text(main), new RegExp(ABSENT));
assert.doesNotMatch(text(main), /gap_reason|source_empty|\/api\//);
view.destroy();
'''.replace("ROW", json.dumps(row)).replace("EXPECTED", json.dumps(expected.replace("（", "\\（").replace("）", "\\）")))
       .replace("ABSENT", json.dumps(absent)))
