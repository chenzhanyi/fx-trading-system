"""主 K 線：逐分鐘合併、發布時機、無報價多來源判定、估 ask 凍結、不可變與可重現、下游轉接。

全部用 tmp_path 裡的 LiveStore / MasterStore，不碰真的 data/live、data/master、data/shadow。
"""
import json
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from fx.bridge.livestore import LIVE_COLS, LiveStore
from fx.master.adapters import MasterBrokerEmpty, MasterLiveStore, served_sources, wrap
from fx.master.builder import MasterBuilder
from fx.master.core import MIN_NS, NS, SourceTape, subtract_ranges
from fx.master.policy import PolicyError, load_policy, policy_sha256, validate
from fx.master.store import ImmutableViolation, MasterStore, chain_next

REAL, DEMO = "fxcm-usdreal03", "fxcm-usddemo02"
SYM = "EURUSD"
T0 = pd.Timestamp("2026-12-02T10:00:00Z")   # 週三，交易時段內
SYMBOLS = {SYM: {"session": {"week_open": "Sun 17:00", "week_close": "Fri 17:00", "daily_break": None},
                 "pip_size": 0.0001}}


def minute(i):
    return T0 + pd.Timedelta(minutes=i)


def rows(minutes, *, recv=62.0, price=1.10, ask=True, backfill=False, spread_pts=13.0, recv_at=None):
    """minutes: 相對 T0 的分鐘；recv：收盤後幾秒收到（或 recv_at 絕對時刻）。"""
    out = []
    for k, i in enumerate(minutes):
        bid = price + 0.0001 * i
        row = {c: np.nan for c in LIVE_COLS}
        row.update(time=minute(i), bid_open=bid, bid_high=bid + 0.0002, bid_low=bid - 0.0002, bid_close=bid,
                   ticks=10, spread_close=spread_pts, spread_max=spread_pts, spread_avg=spread_pts, spread_n=10,
                   backfill=backfill, ask_rule="live_avg" if ask else "missing_prior_session_spread",
                   point=0.00001, digits=5, offset_s=0, offset_from="", time_server=0,
                   recv_time=(recv_at if recv_at is not None else minute(i) + pd.Timedelta(seconds=60 + recv)))
        if ask:
            for f in ("open", "high", "low", "close"):
                row[f"ask_{f}"] = round(row[f"bid_{f}"] + spread_pts * 0.00001, 5)
        out.append(row)
    return pd.DataFrame(out, columns=LIVE_COLS)


@pytest.fixture
def policy():
    pol = load_policy()
    pol = json.loads(json.dumps(pol))
    pol["start_utc"] = T0.isoformat()
    pol["symbols"] = [SYM]
    pol["priority"] = [REAL, DEMO]
    pol["ask_estimate"]["fixed_spread_pips"] = {SYM: 1.6}
    pol["serve"] = {SYM: False}
    for key in ("max_dev_pips", "max_spread_pips"):
        pol["cross_check"][key] = {SYM: pol["cross_check"][key][SYM]}
    pol["source_digits"] = {src: {SYM: table[SYM]}
                            for src, table in pol["source_digits"].items() if src in (REAL, DEMO)}
    return validate(pol)


class Env:
    def __init__(self, tmp_path, policy, empties=None):
        self.live = LiveStore(tmp_path / "live")
        self.store = MasterStore(tmp_path / "master")
        self.empties = empties if empties is not None else {}
        self.beats = {}
        self.builder = MasterBuilder(self.live, self.store, SYMBOLS, policy,
                                     empty_ranges=lambda s, y: self.empties.get(s),
                                     heartbeats=lambda: self.beats)

    def write(self, source, frame):
        self.live.write(source, SYM, frame)

    def advance(self, at):
        return self.builder.advance(SYM, now=pd.Timestamp(at))

    def master(self, kinds=None):
        return self.store.read(SYM, kinds=kinds).set_index("time")


def evidence(row):
    return json.loads(row["master_evidence"])


# ── 選根 ──

def test_top_priority_published_as_soon_as_it_arrives(tmp_path, policy):
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-5, 3), recv=2, price=1.10))
    env.write(DEMO, rows(range(-5, 3), recv=1, price=1.20))
    env.advance(minute(3) + pd.Timedelta(seconds=10))
    m = env.master()
    assert list(m.loc[minute(0):minute(2), "source"]) == [REAL] * 3
    # 第 0 分鐘：t+60s 時 Real03 還沒到（t+62s），第一個看得到它的格點是 t+65s。
    assert m.loc[minute(0), "master_decided_at"] == minute(1) + pd.Timedelta(seconds=5)
    assert m.loc[minute(0), "master_basis"] == "top_priority"
    assert m.loc[minute(0), "bid_close"] == pytest.approx(1.10)


def test_waits_grace_for_live_higher_priority_then_late_bar_is_only_logged(tmp_path, policy):
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-5, 0), recv=2))
    env.write(REAL, rows([1, 2], recv=200))               # 第 0 分鐘缺，之後的根整批晚到
    env.write(DEMO, rows(range(-5, 3), recv=1, price=1.20))
    env.advance(minute(1) + pd.Timedelta(seconds=100))     # 寬限 120s 未到、Real03 未過 0 分鐘
    assert minute(0) not in env.master().index
    status = env.builder.read_status(SYM)
    assert status["waiting"]["minute"] == minute(0).isoformat() and REAL in status["waiting"]["reason"]
    env.advance(minute(3) + pd.Timedelta(seconds=30))
    m = env.master()
    assert m.loc[minute(0), "source"] == DEMO
    assert m.loc[minute(0), "master_basis"] == "fallback_after_grace"
    assert m.loc[minute(0), "master_decided_at"] == minute(1) + pd.Timedelta(seconds=120)
    # Real03 的第 0 分鐘事後才到：主 K 線不變，晚到被記錄（主 K 線前進到晚到時刻之後才掃）。
    env.write(REAL, rows([0], recv=400))
    env.write(REAL, rows(range(3, 12), recv=2))
    env.write(DEMO, rows(range(3, 12), recv=1, price=1.20))
    env.advance(minute(12))
    assert env.master().loc[minute(0), "source"] == DEMO
    late = [json.loads(x) for x in (env.store.sym_dir(SYM) / "late.jsonl").read_text().splitlines()]
    assert any(x["minute"] == minute(0).isoformat() and x["category"] == "higher_priority_late" for x in late)


def test_short_silence_of_higher_priority_still_waits_grace(tmp_path, policy):
    """Real03 偶爾整批遲到 3 分鐘（2026-11-30 07:55–07:57 實況）：超過 180 秒沒聲音≠不等它。"""
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-5, -3), recv=2))                                  # 最後一根 09:57:02 收到
    env.write(REAL, rows(range(-3, 3), recv_at=minute(2) + pd.Timedelta(seconds=55)))
    env.write(DEMO, rows(range(-5, 3), recv=1, price=1.20))
    env.advance(minute(4))
    m = env.master()
    assert list(m.loc[minute(0):minute(2), "source"]) == [REAL] * 3
    assert m.loc[minute(0), "master_decided_at"] == minute(2) + pd.Timedelta(seconds=55)   # 剛好落在格點上


def test_long_silent_higher_priority_is_not_waited_for(tmp_path, policy):
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-30, -15), recv=2))          # 靜默 15 分鐘（> long_dead 600s）
    env.write(DEMO, rows(range(-30, 3), recv=1, price=1.20))
    env.advance(minute(3) + pd.Timedelta(seconds=10))
    m = env.master()
    assert m.loc[minute(0), "source"] == DEMO
    assert m.loc[minute(0), "master_basis"] == "fallback_higher_settled"
    assert m.loc[minute(0), "master_decided_at"] == minute(1) + pd.Timedelta(seconds=5)


def test_full_bar_from_lower_priority_beats_bid_only_from_higher(tmp_path, policy):
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-5, 3), recv=2, ask=False, backfill=True))
    env.write(DEMO, rows(range(-5, 3), recv=1, price=1.20))
    env.advance(minute(3) + pd.Timedelta(seconds=10))
    m = env.master()
    assert m.loc[minute(0), "source"] == DEMO
    assert m.loc[minute(0), "ask_provenance"] == "source"


# ── 缺 ask ──

def test_bid_only_waits_grace_for_a_full_bar_from_a_live_source(tmp_path, policy):
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-5, 3), recv=2, ask=False, backfill=True))
    env.write(DEMO, rows(range(-5, 0), recv=1, price=1.20))
    env.write(DEMO, rows(range(0, 3), recv=90, price=1.20))                       # 寬限內才到
    env.advance(minute(5))
    m = env.master()
    assert list(m.loc[minute(0):minute(2), "source"]) == [DEMO] * 3
    assert set(m.loc[minute(0):minute(2), "ask_provenance"]) == {"source"}


def test_bid_only_gets_frozen_estimated_ask_pooled_from_other_source(tmp_path, policy):
    env = Env(tmp_path, policy)
    # Demo02 前三個交易日同一時段有實時點差 42 點；Real03 那時段從來沒有實時樣本。
    for day in (1, 2, 3):
        base = T0 - pd.Timedelta(days=day)
        frame = rows(range(-10, 11), recv=1, price=1.20, spread_pts=42.0)
        frame["time"] = [base + pd.Timedelta(minutes=i) for i in range(-10, 11)]
        frame["recv_time"] = frame["time"] + pd.Timedelta(seconds=61)
        env.write(DEMO, frame)
    env.write(REAL, rows(range(0, 3), recv=900, ask=False, backfill=True))   # 收盤後 15 分鐘才回補、無 ask
    env.advance(minute(20))
    m = env.master()
    row = m.loc[minute(0)]
    assert row["source"] == REAL and row["master_basis"] == "estimated_ask"
    assert row["ask_rule"] == "master_est_pooled" and row["ask_provenance"] == "master_estimated"
    assert row["ask_spread_pts"] == pytest.approx(42.0)
    assert row["ask_close"] == pytest.approx(round(row["bid_close"] + 42.0 * 0.00001, 5))
    assert evidence(row)["estimate"]["rule"] == "master_est_pooled"
    # 之後點差樣本變了也不重算（已發布行不可變）。
    frozen = env.store.read(SYM, kinds=None)
    env.write(DEMO, rows(range(-200, -100), recv=1, price=1.2, spread_pts=99.0))
    env.advance(minute(40))
    again = env.store.read(SYM, kinds=None)
    pd.testing.assert_frame_equal(frozen, again.iloc[:len(frozen)])


def test_bid_only_without_any_observation_falls_back_to_fixed_worse_spread(tmp_path, policy):
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(0, 3), recv=2, ask=False, backfill=True))
    env.advance(minute(10))
    row = env.master().loc[minute(0)]
    assert row["ask_rule"] == "master_est_fixed"
    assert row["ask_spread_pts"] == pytest.approx(16.0)          # 1.6 pips = 16 points


# ── 券商無報價 ──

def _missing_minute_setup(env, *, demo_alive):
    env.write(REAL, rows([*range(-5, 0), 1, 2, 3], recv=2))
    if demo_alive:
        env.write(DEMO, rows([*range(-5, 0), 1, 2, 3], recv=1, price=1.2))
    else:
        env.write(DEMO, rows(range(-120, -100), recv=1, price=1.2))


def test_dead_source_abstains_so_one_live_confirmation_publishes_empty(tmp_path, policy):
    env = Env(tmp_path, policy)
    _missing_minute_setup(env, demo_alive=False)
    env.advance(minute(0))                                   # 建立首見日誌（尚無確認）
    seen_at = minute(1) + pd.Timedelta(seconds=30)
    env.empties[REAL] = [(int(minute(-5).timestamp()), int(minute(1).timestamp()))]
    env.advance(seen_at)                                     # 這一輪第一次看到確認 ⟹ seen=seen_at
    env.advance(minute(6))
    row = env.master().loc[minute(0)]
    assert row["kind"] == "empty" and row["master_basis"] == "empty_live_confirmed"
    assert evidence(row)["abstain"] == [DEMO]
    # 有人棄權 ⟹ 確認可見後再等一個寬限。
    assert row["master_decided_at"] == seen_at + pd.Timedelta(seconds=120)
    assert env.store.empty_ranges(SYM) == [(int(minute(0).timestamp()), int(minute(1).timestamp()))]
    # 按時間順序發布：第 1 分鐘的 Real03 根 10:02:02 就到了，也要等第 0 分鐘決定之後。
    assert env.master().loc[minute(1), "master_decided_at"] == row["master_decided_at"]


def test_live_source_that_does_not_confirm_blocks_forever(tmp_path, policy):
    """活著的來源沒說「無報價」⟹ 寧可停，不設逾時（fail closed）。"""
    env = Env(tmp_path, policy)
    env.write(REAL, rows([*range(-5, 0), *range(1, 300)], recv=2))
    env.write(DEMO, rows([*range(-5, 0), *range(1, 300)], recv=1, price=1.2))
    env.advance(minute(0))
    env.empties[REAL] = [(int(minute(-5).timestamp()), int(minute(1).timestamp()))]
    env.advance(minute(280))
    assert minute(0) not in env.master().index
    reason = env.builder.read_status(SYM)["waiting"]["reason"]
    assert DEMO in reason and "passed" in reason
    env.empties[DEMO] = [(int(minute(-1).timestamp()), int(minute(1).timestamp()))]
    env.advance(minute(290))                 # 這一輪才第一次看到 Demo02 的確認 ⟹ 可見時刻 = 本輪
    assert minute(0) not in env.master().index
    env.advance(minute(291))
    assert env.master().loc[minute(0), "master_basis"] == "empty_all_confirmed"


def test_all_sources_dead_means_no_witness_and_waits(tmp_path, policy):
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-120, -100), recv=2))
    env.write(DEMO, rows(range(-120, -100), recv=1))
    env.advance(minute(0))
    env.empties[REAL] = [(int(minute(-5).timestamp()), int(minute(1).timestamp()))]
    env.advance(minute(30))
    assert minute(0) not in env.master().index


def test_hindsight_range_does_not_make_a_later_arriving_bar_empty(tmp_path, policy):
    """接收端的確認區間是「EA 把有的都發了」，事後也覆蓋有價分鐘；代理不可把晚到的根當成無報價。"""
    env = Env(tmp_path, policy)
    env.empties[REAL] = [(int(minute(-60).timestamp()), int(minute(30).timestamp()))]   # 日誌建立前已存在
    env.write(REAL, rows([*range(-5, 0), 1, 2, 3], recv=2))
    env.write(REAL, rows([0], recv=600))                     # 第 0 分鐘 10 分鐘後才到
    env.write(DEMO, rows(range(-120, -100), recv=1))
    env.advance(minute(15))
    row = env.master().loc[minute(0)]
    assert row["kind"] == "bar" and row["source"] == REAL


# ── 可重現、不可變 ──

def _messy_world(env):
    env.write(REAL, rows(range(-10, 40), recv=2))
    env.write(REAL, rows(range(40, 50), recv_at=minute(52)))           # 整批遲到
    env.write(REAL, rows(range(55, 70), recv=3, ask=False, backfill=True))
    env.write(DEMO, rows([*range(-10, 44), *range(60, 75)], recv=1, price=1.2))
    env.empties[REAL] = [(int(minute(50).timestamp()), int(minute(55).timestamp()))]


def test_incremental_build_equals_one_shot_build(tmp_path, policy):
    one = Env(tmp_path / "one", policy)
    step = Env(tmp_path / "step", policy)
    _messy_world(one)
    _messy_world(step)
    one.advance(minute(90))
    now = minute(0)
    while now < minute(90):
        now += pd.Timedelta(seconds=37)
        step.advance(min(now, minute(90)))
    a, b = one.store.read(SYM, kinds=None), step.store.read(SYM, kinds=None)
    assert len(a) == 75                     # 第 75 分鐘起沒有任何來源 ⟹ 停住等
    pd.testing.assert_frame_equal(a, b)
    assert set(a["master_basis"]) >= {"top_priority", "fallback_after_grace", "empty_live_confirmed",
                                      "estimated_ask", "fallback_higher_settled"}


def test_store_refuses_rewrites_and_chain_detects_tampering(tmp_path, policy):
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-5, 5), recv=2))
    env.advance(minute(5))
    published = env.store.read(SYM, kinds=None)
    with pytest.raises(ImmutableViolation):
        env.store.append(SYM, published.tail(1))
    forged = published.tail(1).assign(time=minute(30), master_decided_at=minute(31))
    with pytest.raises(ImmutableViolation, match="鏈式雜湊"):
        env.store.append(SYM, forged)
    assert env.store.verify_chain(SYM)["ok"]
    path = env.store.day_files(SYM)[0]
    frame = pd.read_parquet(path)
    frame.loc[frame["kind"] == "bar", "bid_close"] += 0.0001
    frame.to_parquet(path, index=False)
    report = env.store.verify_chain(SYM)
    assert not report["ok"] and report["errors"][0]["error"] == "chain_mismatch"


def test_policy_fingerprint_ignores_runtime_switches_and_validates(policy):
    flipped = json.loads(json.dumps(policy))
    flipped["serve"] = {SYM: True}
    flipped["build_in_readers"] = not policy["build_in_readers"]
    assert policy_sha256(flipped) == policy_sha256(policy)
    changed = json.loads(json.dumps(policy))
    changed["grace_seconds"] = 60
    assert policy_sha256(changed) != policy_sha256(policy)
    bad = json.loads(json.dumps(policy))
    bad["long_dead_seconds"] = 10
    with pytest.raises(PolicyError):
        validate(bad)


def test_subtract_ranges():
    assert subtract_ranges([(0, 100)], [(10, 20), (50, 60)]) == [(0, 10), (20, 50), (60, 100)]
    assert subtract_ranges([(0, 100)], [(0, 100)]) == []


def test_tape_ignores_unaligned_rows():
    frame = rows([0, 1])
    frame.loc[1, "time"] = minute(1) + pd.Timedelta(seconds=5)
    tape = SourceTape(REAL, frame, alive_lookback_ns=60 * MIN_NS)
    assert len(tape.t) == 1


# ── 下游轉接 ──

class FakeOld:
    def __init__(self):
        self.calls = []

    def read(self, source, symbol, start=None, end=None, now=None):
        self.calls.append((source, symbol, now))
        return pd.DataFrame({"time": [], "marker": []})

    def route_for(self, symbol):
        return {"mode": "failover", "enabled": True, "primary": REAL, "backup": DEMO}

    def sources_for(self, source, symbol):
        return (REAL, DEMO)


class FakeEmpty:
    def ranges(self, source, symbol):
        return [("old", source)]

    def ranges_for_sources(self, sources, symbol):
        return [("old-both", tuple(sources))]


def test_adapter_passthrough_when_not_served(tmp_path, policy):
    old = FakeOld()
    live = MasterLiveStore(old, MasterStore(tmp_path / "m"), {**policy, "build_in_readers": False})
    live.read(REAL, SYM, start=minute(0), end=minute(5), now=minute(6))
    assert old.calls == [(REAL, SYM, minute(6))]
    assert live.route_for(SYM)["mode"] == "failover"
    assert live.sources_for(REAL, SYM) == (REAL, DEMO)
    be = MasterBrokerEmpty(FakeEmpty(), MasterStore(tmp_path / "m"), policy)
    assert be.ranges_for_sources((REAL, DEMO), SYM) == [("old-both", (REAL, DEMO))]


@pytest.fixture
def master_query_clock():
    # 轉接層只查最近 14 天。讓查詢與合成行情同時推進，避免取決於執行測試的日期。
    with patch("fx.master.adapters.pd", wraps=pd) as clock:
        clock.Timestamp.now.return_value = minute(6)
        yield


def test_adapter_serves_master_bars_and_empties(tmp_path, policy, master_query_clock):
    env = Env(tmp_path, policy)
    _missing_minute_setup(env, demo_alive=False)
    env.empties[REAL] = [(int(minute(-5).timestamp()), int(minute(1).timestamp()))]
    env.advance(minute(6))
    served = {**policy, "serve": {SYM: True}, "build_in_readers": False}
    old = FakeOld()
    live = MasterLiveStore(old, env.store, served)
    bars = live.read(REAL, SYM, start=minute(-5), end=minute(3), now=minute(6))
    assert old.calls == []
    assert minute(0) not in set(bars["time"]) and minute(1) in set(bars["time"])
    assert {"bid_close", "ask_close", "source", "recv_time", "ticks", "backfill"} <= set(bars.columns)
    assert live.route_for(SYM) is None and live.sources_for(REAL, SYM) == (REAL,)
    assert live.read(DEMO, SYM).columns.tolist() == ["time", "marker"]          # 其他來源仍走舊路徑
    be = MasterBrokerEmpty(FakeEmpty(), env.store, served)
    assert be.ranges(REAL, SYM) == [(int(minute(0).timestamp()), int(minute(1).timestamp()))]
    assert be.ranges(DEMO, SYM) == [("old", DEMO)]


def test_runner_admits_master_bars_and_skips_master_empty(tmp_path, policy, master_query_clock):
    """runner._admit 吃主 K 線：缺的分鐘只要主 K 線發布了 empty 就跳過，否則停住。"""
    from fx.shadow.runner import _admit
    env = Env(tmp_path, policy)
    _missing_minute_setup(env, demo_alive=False)
    env.empties[REAL] = [(int(minute(-5).timestamp()), int(minute(1).timestamp()))]
    env.advance(minute(6))
    served = {**policy, "serve": {SYM: True}, "build_in_readers": False}
    live = MasterLiveStore(FakeOld(), env.store, served)
    be = MasterBrokerEmpty(FakeEmpty(), env.store, served)
    market = live.read(REAL, SYM, start=minute(-5), end=minute(4))
    eligible, gap, skipped = _admit(market, minute(0), SYMBOLS[SYM]["session"], (),
                                    lambda: be.ranges(REAL, SYM))
    assert gap is None and list(eligible["time"]) == [minute(1), minute(2), minute(3)]
    assert skipped[0]["start"] == minute(0) and skipped[0]["minutes"] == 1
    eligible, gap, _ = _admit(market, minute(0), SYMBOLS[SYM]["session"], (), lambda: [])
    assert gap == minute(0)


def test_wrap_is_identity_when_master_is_off(tmp_path, policy):
    path = tmp_path / "off.yaml"
    off = {**policy, "build_in_readers": False, "serve": {SYM: False}}
    import yaml
    path.write_text(yaml.safe_dump(off), encoding="utf-8")
    old, be = FakeOld(), FakeEmpty()
    assert wrap(old, be, None, SYMBOLS, policy_path=path) == (old, be)
    assert wrap(old, be, None, SYMBOLS, policy_path=tmp_path / "missing.yaml") == (old, be)


def test_reader_build_failure_never_breaks_the_reader(tmp_path, policy, capsys):
    class Boom:
        def advance(self, *a, **k):
            raise RuntimeError("boom")
    old = FakeOld()
    live = MasterLiveStore(old, MasterStore(tmp_path / "m"), {**policy, "build_in_readers": True}, Boom())
    live.read(REAL, SYM, start=minute(0), end=minute(1))
    assert old.calls and "boom" in capsys.readouterr().err


# ── 跨來源核對、單根自檢、降級、本機斷網 ──

THIRD = "fxcm-third01"


@pytest.fixture
def policy3(policy):
    pol = json.loads(json.dumps(policy))
    pol["priority"] = [REAL, DEMO, THIRD]
    pol["source_digits"][THIRD] = {SYM: 5}
    return validate(pol)


def flags(row):
    return set(filter(None, (row["master_flags"] or "").split(",")))


def _with(frame, minute_i, **values):
    frame = frame.copy()
    hit = frame["time"] == minute(minute_i)
    for col, value in values.items():
        frame.loc[hit, col] = value
    return frame


def test_deviant_source_is_outvoted_for_that_minute_only(tmp_path, policy3):
    env = Env(tmp_path, policy3)
    real = rows(range(-5, 3), recv=2)
    real = _with(real, 0, **{c: 1.11 for c in ("bid_open", "bid_high", "bid_low", "bid_close")})
    real = _with(real, 0, **{c: 1.1113 for c in ("ask_open", "ask_high", "ask_low", "ask_close")})
    env.write(REAL, real)
    env.write(DEMO, rows(range(-5, 3), recv=1))
    env.write(THIRD, rows(range(-5, 3), recv=1))
    env.advance(minute(3) + pd.Timedelta(seconds=10))
    m = env.master()
    assert m.loc[minute(0), "source"] == DEMO and "deviant_rejected" in flags(m.loc[minute(0)])
    assert evidence(m.loc[minute(0)])["deviant"] == [REAL]
    assert m.loc[minute(1), "source"] == REAL and not flags(m.loc[minute(1)])


def test_two_sources_that_disagree_are_flagged_not_rejected(tmp_path, policy):
    """只有兩個來源時分不出誰錯：照優先序取，標 sources_disagree。"""
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-5, 3), recv=2, price=1.10))
    env.write(DEMO, rows(range(-5, 3), recv=1, price=1.20))
    env.advance(minute(3) + pd.Timedelta(seconds=10))
    row = env.master().loc[minute(0)]
    assert row["source"] == REAL and flags(row) == {"sources_disagree"}


def test_cross_check_waits_briefly_for_the_other_live_source(tmp_path, policy):
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-5, 3), recv=2))
    env.write(DEMO, rows(range(-5, 0), recv=1))
    env.write(DEMO, rows(range(0, 3), recv=40))             # Demo02 這幾根晚 40 秒（仍活著）
    env.advance(minute(3) + pd.Timedelta(seconds=50))
    row = env.master().loc[minute(0)]
    assert row["source"] == REAL and flags(row) == {"unchecked"}
    # 最多等 check_wait_seconds（10 秒）：t+62 送到、t+70 決策
    assert row["master_decided_at"] == minute(1) + pd.Timedelta(seconds=10)


@pytest.mark.parametrize("bad, reason", [
    ({"ask_close": 1.104, "ask_high": 1.1045}, "spread_too_wide"),
    ({"digits": 3}, "precision_mismatch"),
    ({"bid_high": 1.0}, "ohlc_inconsistent"),
    ({"ask_close": 1.09}, "ask_below_bid_or_inconsistent"),
])
def test_bar_that_fails_self_check_is_not_used(tmp_path, policy, bad, reason):
    env = Env(tmp_path, policy)
    env.write(REAL, _with(rows(range(-5, 3), recv=2), 0, **bad))
    env.write(DEMO, rows(range(-5, 3), recv=1))
    env.advance(minute(3) + pd.Timedelta(seconds=10))
    row = env.master().loc[minute(0)]
    assert row["source"] == DEMO
    assert evidence(row)["sources"][REAL]["reject"] == reason


def test_long_deviating_source_is_degraded_and_not_waited_for(tmp_path, policy3):
    env = Env(tmp_path, policy3)
    env.write(REAL, rows(range(-40, 0), recv=2, price=1.13))   # 過去 40 分鐘一直偏 300 點
    env.write(REAL, rows(range(0, 3), recv=100))               # 這幾根正常但晚到
    env.write(DEMO, rows(range(-40, 3), recv=1))
    env.write(THIRD, rows(range(-40, 3), recv=1))
    env.advance(minute(3) + pd.Timedelta(seconds=10))
    row = env.master().loc[minute(0)]
    assert row["source"] == DEMO
    assert evidence(row)["health"][REAL]["degraded"] is True
    assert row["master_decided_at"] == minute(1) + pd.Timedelta(seconds=5)   # 不等降級來源


def test_all_sources_silent_is_local_network_outage_and_backfill_is_flagged(tmp_path, policy):
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-10, 0), recv=2))
    env.write(DEMO, rows(range(-10, 0), recv=1))
    env.advance(minute(8))
    assert "本機網路中斷" in env.builder.read_status(SYM)["waiting"]["reason"]
    # 網路恢復：EA 歷史回補把斷網期間的分鐘線補回來
    back = minute(20) + pd.Timedelta(seconds=5)
    env.write(REAL, rows(range(0, 20), recv_at=back, backfill=True))
    env.write(DEMO, rows(range(0, 20), recv_at=back, backfill=True))
    env.advance(minute(21))
    m = env.master()
    assert m.loc[minute(0), "source"] == REAL and bool(m.loc[minute(0), "backfill"])
    assert "network_outage" in flags(m.loc[minute(0)])
    assert evidence(m.loc[minute(0)])["network_outage"] is True


def test_heartbeat_without_bars_is_not_called_a_network_outage(tmp_path, policy):
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-10, 0), recv=2))
    env.write(DEMO, rows(range(-10, 0), recv=1))
    env.beats = {REAL: [minute(7) + pd.Timedelta(seconds=50)]}
    env.advance(minute(8))
    reason = env.builder.read_status(SYM)["waiting"]["reason"]
    assert "來源在線但沒有這個品種的分鐘線" in reason and REAL in reason


def test_policy_validates_cross_check(policy):
    bad = json.loads(json.dumps(policy))
    bad["cross_check"]["check_wait_seconds"] = policy["grace_seconds"] + 1
    with pytest.raises(PolicyError):
        validate(bad)
    bad = json.loads(json.dumps(policy))
    bad["source_digits"]["fxcm-unknown"] = {SYM: 5}
    with pytest.raises(PolicyError):
        validate(bad)


def _forge(env, prev_chain, row):
    row = dict(row)
    row.pop("master_chain", None)
    row["master_chain"] = chain_next(prev_chain, row)
    return pd.DataFrame([row])


def test_store_rejects_validly_chained_rows_that_go_back_in_time(tmp_path, policy):
    """偽造者算對了鏈，仍不能追加時間不晚於前沿、或決策時刻倒退的行。"""
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-5, 5), recv=2))
    env.write(DEMO, rows(range(-5, 5), recv=1))
    env.advance(minute(5))
    published = env.store.read(SYM, kinds=None)
    last = published.iloc[-1].to_dict()
    front_chain = last["master_chain"]
    older = _forge(env, front_chain, {**last, "time": published.iloc[0]["time"]})
    with pytest.raises(ImmutableViolation, match="不可改寫"):
        env.store.append(SYM, older)
    earlier_decision = _forge(env, front_chain, {**last, "time": last["time"] + pd.Timedelta(minutes=1),
                                                 "master_decided_at": last["master_decided_at"]
                                                 - pd.Timedelta(seconds=5)})
    with pytest.raises(ImmutableViolation, match="決策時刻"):
        env.store.append(SYM, earlier_decision)
    ok = _forge(env, front_chain, {**last, "time": last["time"] + pd.Timedelta(minutes=1),
                                   "master_decided_at": last["master_decided_at"] + pd.Timedelta(seconds=5)})
    assert env.store.append(SYM, ok) == 1


def test_three_way_disagreement_waits_grace_then_takes_priority(tmp_path, policy3):
    """誰都不和誰一致：寬限內等，寬限到了照優先序取並標記——主 K 線不因核對停下。"""
    env = Env(tmp_path, policy3)
    env.write(REAL, rows(range(-5, 3), recv=2, price=1.10))
    env.write(DEMO, rows(range(-5, 3), recv=1, price=1.11))
    env.write(THIRD, rows(range(-5, 3), recv=1, price=1.12))
    env.advance(minute(4))
    row = env.master().loc[minute(0)]
    assert row["source"] == REAL and "sources_disagree" in flags(row)
    assert row["master_decided_at"] == minute(1) + pd.Timedelta(seconds=120)


def test_reader_catches_up_across_a_weekend(tmp_path, policy):
    """週五收盤 → 週日開盤超過 2 天：讀者仍要自己把主 K 線推過週末，否則服務中的品種開盤後停住。"""
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-5, 3), recv=2))
    env.write(DEMO, rows(range(-5, 3), recv=1))
    env.advance(minute(3))
    front = env.store.frontier(SYM)[0]
    env.builder.clock = lambda: front + pd.Timedelta(days=2, hours=2)
    env.builder._last_advance.clear()   # 不受讀者 2 秒節流影響
    live = MasterLiveStore(FakeOld(), env.store, {**policy, "build_in_readers": True}, env.builder)
    live.read(REAL, SYM, start=minute(0), end=minute(1))
    status = env.builder.read_status(SYM)
    assert status["behind"] is False and status["checked_at"] == (front + pd.Timedelta(days=2, hours=2)).isoformat()


def test_cached_reader_sees_appends_from_another_store_instance(tmp_path, policy):
    """讀者（影子）與寫者（建造者）各持一個 MasterStore：讀檔快取不得讓讀者看到舊內容。"""
    env = Env(tmp_path, policy)
    reader = MasterStore(tmp_path / "master")
    env.write(REAL, rows(range(-5, 40), recv=2))
    env.advance(minute(10))
    first = reader.read(SYM, kinds=None)
    assert len(first) and reader.frontier(SYM)[0] == first["time"].iloc[-1]
    first.loc[:, "bid_close"] = -1.0                     # 改動回傳值不得污染快取
    again = reader.read(SYM, kinds=None)
    assert (again["bid_close"] > 0).all()
    env.advance(minute(30))
    later = reader.read(SYM, kinds=None)
    pd.testing.assert_frame_equal(later, MasterStore(tmp_path / "master").read(SYM, kinds=None))
    assert len(later) > len(again) and reader.frontier(SYM)[0] == later["time"].iloc[-1]


def test_master_read_cache_is_bounded(tmp_path, policy, monkeypatch):
    from fx.master import store as store_mod
    monkeypatch.setattr(store_mod, "READ_CACHE_FILES", 1)
    env = Env(tmp_path, policy)
    env.write(REAL, rows(range(-5, 5), recv=2))
    env.advance(minute(5))
    env.store.read(SYM, kinds=None)
    assert len(env.store._cache) <= 1


# ── T2：工作站優先序、source_digits 清單、無縫切換與多來源轉接 ──

OFFICE, MT4 = "windows-office", "windows-mt4"


def test_repo_master_policy_workstation_priority_and_runtime_fingerprint():
    pol = load_policy()
    assert pol["priority"] == [OFFICE, MT4, REAL, DEMO]
    assert pol["serve_as_source"] == REAL
    assert OFFICE in pol["serve_as_sources"]
    assert pol["source_digits"][OFFICE] == {"EURUSD": [4, 5], "XAUUSD": [2, 3]}
    assert pol["source_digits"][MT4] == {"EURUSD": [4, 5], "XAUUSD": [2, 3]}
    base_sha = policy_sha256(pol)
    for alt in ([], [OFFICE, MT4], [OFFICE]):
        copy = json.loads(json.dumps(pol))
        copy["serve_as_sources"] = alt
        assert policy_sha256(validate(copy)) == base_sha
    for bad_sas in ("windows-office", [123], ["bad source!"]):
        bad = json.loads(json.dumps(pol))
        bad["serve_as_sources"] = bad_sas
        with pytest.raises(PolicyError):
            validate(bad)


def test_source_digits_list_accepts_allowed_and_rejects_mismatch_or_invalid_policy(tmp_path, policy):
    xau = "XAUUSD"
    xau_pol = json.loads(json.dumps(policy))
    xau_pol["symbols"] = [xau]
    xau_pol["priority"] = [OFFICE, MT4]
    xau_pol["ask_estimate"]["fixed_spread_pips"] = {xau: 2.5}
    xau_pol["cross_check"]["max_dev_pips"] = {xau: 30}
    xau_pol["cross_check"]["max_spread_pips"] = {xau: 150}
    xau_pol["serve"] = {xau: False}
    xau_pol["source_digits"] = {OFFICE: {xau: [2, 3]}, MT4: {xau: [2, 3]}}
    xau_pol = validate(xau_pol)

    def xau_rows(minutes, *, digits_by_min=None, default_digits=2, recv=2.0):
        out = []
        for i in minutes:
            bid = 2650.0 + 0.1 * i
            d = (digits_by_min or {}).get(i, default_digits)
            row = {c: np.nan for c in LIVE_COLS}
            row.update(time=minute(i), bid_open=bid, bid_high=bid + 0.2, bid_low=bid - 0.2, bid_close=bid,
                       ask_open=bid + 0.25, ask_high=bid + 0.45, ask_low=bid + 0.05, ask_close=bid + 0.25,
                       ticks=10, spread_close=25.0, spread_max=25.0, spread_avg=25.0, spread_n=10,
                       backfill=False, ask_rule="live_avg", point=0.01, digits=d, offset_s=0,
                       offset_from="", time_server=0,
                       recv_time=minute(i) + pd.Timedelta(seconds=60 + recv))
            out.append(row)
        return pd.DataFrame(out, columns=LIVE_COLS)

    live = LiveStore(tmp_path / "live")
    store = MasterStore(tmp_path / "master")
    syms = {xau: {"session": SYMBOLS[SYM]["session"], "pip_size": 0.1}}
    builder = MasterBuilder(live, store, syms, xau_pol)
    live.write(OFFICE, xau, xau_rows(range(-5, 3), digits_by_min={0: 2, 1: 3, 2: 5}, recv=2))
    live.write(MT4, xau, xau_rows(range(-5, 3), default_digits=2, recv=1))
    builder.advance(xau, now=minute(4))
    m = store.read(xau, kinds=None).set_index("time")
    assert m.loc[minute(0), "source"] == OFFICE and m.loc[minute(0), "master_basis"] == "top_priority"
    assert m.loc[minute(1), "source"] == OFFICE and m.loc[minute(1), "master_basis"] == "top_priority"
    assert m.loc[minute(2), "source"] == MT4
    assert evidence(m.loc[minute(2)])["sources"][OFFICE]["reject"] == "precision_mismatch"

    for invalid in ([], [True, 2], [2, 2], [2, 11], [-1, 2], [2, "3"]):
        bad = json.loads(json.dumps(xau_pol))
        bad["source_digits"][OFFICE][xau] = invalid
        with pytest.raises(PolicyError):
            validate(bad)


def test_seamless_switch_from_legacy_sources_to_workstation_sources(tmp_path):
    pol = json.loads(json.dumps(load_policy()))
    pol["start_utc"] = T0.isoformat()
    pol["symbols"] = [SYM]
    pol["ask_estimate"]["fixed_spread_pips"] = {SYM: 1.6}
    pol["serve"] = {SYM: False}
    for key in ("max_dev_pips", "max_spread_pips"):
        pol["cross_check"][key] = {SYM: pol["cross_check"][key][SYM]}
    pol["source_digits"] = {src: {SYM: table[SYM]} for src, table in pol["source_digits"].items()}
    pol = validate(pol)
    assert pol["priority"] == [OFFICE, MT4, REAL, DEMO]

    env = Env(tmp_path, pol)
    # 階段 1：只有舊來源（fxcm-usdreal03 / fxcm-usddemo02）供價
    env.write(REAL, rows(range(-5, 5), recv=2, price=1.10))
    env.write(DEMO, rows(range(-5, 5), recv=1, price=1.10))
    env.advance(minute(5) + pd.Timedelta(seconds=10))
    before = env.store.read(SYM, kinds=None).set_index("time")
    assert list(before.loc[minute(0):minute(4), "source"]) == [REAL] * 5
    old_chains = before.loc[minute(0):minute(4), "master_chain"].to_dict()

    # 階段 2：切換分鐘起改由工作站來源供價，舊歷史鏈條完全不變，新分鐘以 windows-office 為 top_priority
    env.write(OFFICE, rows(range(5, 10), recv=2, price=1.10))
    env.write(MT4, rows(range(5, 10), recv=1, price=1.10))
    env.advance(minute(10) + pd.Timedelta(seconds=10))
    mid = env.store.read(SYM, kinds=None).set_index("time")
    assert mid.loc[minute(0):minute(4), "master_chain"].to_dict() == old_chains
    assert list(mid.loc[minute(5):minute(9), "source"]) == [OFFICE] * 5
    assert list(mid.loc[minute(5):minute(9), "master_basis"]) == ["top_priority"] * 5

    # 階段 3：windows-office 斷供，寬限後由 windows-mt4 接手
    env.write(MT4, rows(range(10, 13), recv=1, price=1.10))
    env.advance(minute(16))
    after = env.store.read(SYM, kinds=None).set_index("time")
    assert after.loc[minute(0):minute(4), "master_chain"].to_dict() == old_chains
    assert list(after.loc[minute(10):minute(12), "source"]) == [MT4] * 3
    assert list(after.loc[minute(10):minute(12), "master_basis"]) == ["fallback_after_grace"] * 3
    assert env.store.verify_chain(SYM)["ok"]


def test_adapter_serves_both_legacy_and_workstation_sources(tmp_path, policy, master_query_clock):
    env = Env(tmp_path, policy)
    _missing_minute_setup(env, demo_alive=False)
    env.empties[REAL] = [(int(minute(-5).timestamp()), int(minute(1).timestamp()))]
    env.advance(minute(6))
    served = {**policy, "serve": {SYM: True}, "serve_as_source": REAL,
              "serve_as_sources": [OFFICE], "build_in_readers": False}
    assert served_sources(served) == {REAL, OFFICE}
    old = FakeOld()
    live = MasterLiveStore(old, env.store, served)
    be = MasterBrokerEmpty(FakeEmpty(), env.store, served)
    expected_empty = [(int(minute(0).timestamp()), int(minute(1).timestamp()))]
    for src in (REAL, OFFICE):
        assert live.served(src, SYM) is True
        bars = live.read(src, SYM, start=minute(-5), end=minute(3), now=minute(6))
        assert minute(0) not in set(bars["time"]) and minute(1) in set(bars["time"])
        assert live.sources_for(src, SYM) == (src,)
        assert be.ranges(src, SYM) == expected_empty
        assert be.ranges_for_sources((src,), SYM) == expected_empty
    assert old.calls == []
    for other in (DEMO, MT4):
        assert live.served(other, SYM) is False
        assert live.read(other, SYM).columns.tolist() == ["time", "marker"]
        assert be.ranges(other, SYM) == [("old", other)]
