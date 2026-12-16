"""主 K 線的歷史多數表決。所有報價均為 2021 年合成價格。"""
import pandas as pd
import pytest

from fx.master import core


START = pd.Timestamp("2021-02-03T08:00:00Z")
CHECK = {"cross_check": {"health_window_minutes": 60, "health_min_compared": 10,
                         "max_dev_pips": {"EURUSD": 5}, "degrade_ratio": 0.2}}


def tape(name, price):
    stamps = pd.date_range(START, periods=12, freq="min")
    data = {"time": stamps, "recv_time": stamps + pd.Timedelta(minutes=1)}
    data.update({col: price for col in core.BID})
    data.update({col: price + .0001 for col in core.ASK})
    return core.SourceTape(name, pd.DataFrame(data), alive_lookback_ns=60 * core.MIN_NS)


@pytest.mark.parametrize("source_count", [1, 2])
def test_no_window_read_when_there_are_too_few_sources_to_vote(source_count):
    class CountReads:
        def __init__(self, source):
            self.source = source
            self.reads = []

        def __getattr__(self, attr):
            self.reads.append(attr)
            return getattr(self.source, attr)

    sources = [CountReads(tape(str(i), 1.1 + i * .01)) for i in range(source_count)]
    assert core.health(START.value + 12 * core.MIN_NS, sources, CHECK, "EURUSD", .0001) == {}
    assert all(not s.reads for s in sources)


def test_third_source_enables_majority_and_keeps_both_agreeing_sources():
    sources = [tape("a", 1.1), tape("b", 1.1), tape("c", 1.135)]
    result = core.health(START.value + 12 * core.MIN_NS, sources, CHECK, "EURUSD", .0001)
    assert result == {
        "a": {"compared": 12, "deviant": 0, "degraded": False},
        "b": {"compared": 12, "deviant": 0, "degraded": False},
        "c": {"compared": 12, "deviant": 12, "degraded": True},
    }


def test_two_sources_keep_current_bar_disagreement_evidence():
    sources = [tape("a", 1.1), tape("b", 1.135)]
    policy = {**CHECK, "cross_check": {**CHECK["cross_check"], "check_wait_seconds": 10},
              "stale_seconds": 180, "grace_seconds": 120, "long_dead_seconds": 600, "grid_seconds": 5}
    session = {"week_open": "Sun 17:00", "week_close": "Fri 17:00"}
    decisions, waiting = core.run_decisions(sources, policy, session, START.value, 0,
                                            START.value + core.MIN_NS, symbol="EURUSD", pip_size=.0001)
    assert waiting is None
    first, = decisions
    assert first.source_rank == 0 and first.flags == ["sources_disagree"]
    assert first.evidence["cross_check"] == {"a": -.035, "b": .035}
    assert "health" not in first.evidence
