"""實盤並軌 P2：fx-next lane（只記不送）的快速測試——登記表、判定根、對應規則、格式、崩潰續跑（假引擎）。

真引擎的逐筆等價與真進程 kill -9 在 tests/test_fx_next_lane_engine.py（slow，需要 fx-next venv）。
"""
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from fx.bridge.livestore import LiveStore
from fx.data import config
from fx.live import fx_next_lane as lane_mod
from fx.live.fx_next_lane import FxNextLane, MarketFeed, TradeLog, bucket_end, decision_events
from fx.live.fx_next_map import build_book, leg_id, map_positions, Unmappable
from fx.live.fx_next_registry import (FxNextPipelineSpec, load_registry, pin_problems, upstream_pins,
                                      sha256_file)
from fx.live.recorder import TargetRecorder
from fx.live.target_book import TargetBookError, intent_sha256, validate

M = lambda s: int(pd.Timestamp(s).timestamp() // 60)  # noqa: E731
RULE = config.ROOT / "config" / "fx_next_rules" / "golden_synth_h1_sma_eurusd.yaml"
SYM = config.symbols()["EURUSD"]


def _spec(tmp_path=None, **kw):
    base = dict(id="test-unit", test=True, strategy="unit_rule", rule=RULE, rule_sha256=sha256_file(RULE),
                version="GOLDEN_SYNTH_H1_SMA-BASE", symbol="EURUSD", source="unit-src", timeframe="H1",
                go_live=pd.Timestamp("2025-12-07T22:00:00Z"), warmup_days=3, risk_pct=1.0,
                upstream_revision="a" * 40, lock_sha256="b" * 64)
    base.update(kw)
    return FxNextPipelineSpec(**base)


# ── 登記表 ─────────────────────────────────────────────
def test_committed_registry_has_exactly_one_flagged_test_pipeline():
    specs = load_registry()
    assert len(specs) == 1
    spec = specs[0]
    assert spec.problem is None and spec.test and spec.id.startswith("test-")
    assert spec.symbol in ("EURUSD", "XAUUSD") and spec.timeframe == "H1"
    assert spec.rule.is_file() and sha256_file(spec.rule) == spec.rule_sha256
    assert spec.strategy_id.startswith("fxnext:golden_synth_h1_sma:")
    up = config.settings()["fx_next_backend"]["upstream_root"]
    if Path(up).is_dir():
        assert pin_problems(spec, upstream_pins(Path(up))) == [], "登記的上游釘子應與目前的上游一致"


def _write_registry(tmp_path, entries):
    path = tmp_path / "reg.yaml"
    path.write_text(yaml.safe_dump({"schema_version": 1, "pipelines": entries}, allow_unicode=True), encoding="utf-8")
    return path


def _entry(**kw):
    e = {"id": "test-a", "test": True, "strategy": "golden_synth_h1_sma", "rule": str(RULE),
         "rule_sha256": sha256_file(RULE), "version": "V", "symbol": "EURUSD", "source": "fxcm-usdreal03",
         "decision_timeframe": "H1", "go_live_utc": "2026-11-29T22:00:00+00:00",
         "upstream": {"revision": "a" * 40, "lock_sha256": "b" * 64}}
    e.update(kw)
    return e


@pytest.mark.parametrize("bad, reason", [
    ({"symbol": "EURGBP"}, "品種"),
    ({"id": "prod-a"}, "測試管道"),              # test: true 但 id 不以 test- 開頭
    ({"decision_timeframe": "W1"}, "判定週期"),
    ({"go_live_utc": "2026-11-29T22:00:00"}, "時區"),
    ({"upstream": {"revision": "x"}}, "upstream"),
])
def test_bad_registry_entry_pauses_only_that_pipeline(tmp_path, bad, reason):
    good = _entry(id="test-good")
    path = _write_registry(tmp_path, [good, _entry(id="test-bad", **{k: v for k, v in bad.items() if k != "id"})
                                      if "id" not in bad else _entry(**bad)])
    specs = load_registry(path)
    assert specs[0].problem is None
    assert specs[1].problem and reason in specs[1].problem


def test_pin_mismatch_reasons(tmp_path):
    spec = _spec()
    current = {"revision": "c" * 40, "lock_sha256": "b" * 64}
    problems = pin_problems(spec, current)
    assert len(problems) == 1 and "REVISION" in problems[0]
    changed = tmp_path / "rule.yaml"
    changed.write_text(RULE.read_text(encoding="utf-8") + "\n# edit\n", encoding="utf-8")
    problems = pin_problems(_spec(rule=changed), {"revision": "a" * 40, "lock_sha256": "d" * 64})
    assert any("鎖定檔" in p for p in problems) and any("規則檔" in p for p in problems)


# ── 判定根 ─────────────────────────────────────────────
def test_h1_decision_events_use_first_minute_after_close_and_cross_weekend():
    mins = np.array([M("2025-12-05T20:58Z"), M("2025-12-05T20:59Z"), M("2025-12-05T21:00Z"),
                     M("2025-12-05T21:59Z"), M("2025-12-07T22:00Z"), M("2025-12-07T22:01Z"), M("2025-12-07T23:00Z")])
    ev = decision_events(mins, "H1", M("2025-12-05T00:00Z"), None)
    assert ev == [(M("2025-12-05T21:00Z"), M("2025-12-05T21:00Z"), M("2025-12-05T22:00Z")),
                  (M("2025-12-05T22:00Z"), M("2025-12-07T22:00Z"), M("2025-12-07T23:00Z")),
                  (M("2025-12-07T23:00Z"), M("2025-12-07T23:00Z"), M("2025-12-08T00:00Z"))]
    # 上線之後才算；as_of_bar 之後才算
    assert decision_events(mins, "H1", M("2025-12-07T22:00Z"), None)[0][1] == M("2025-12-07T22:00Z")
    assert decision_events(mins, "H1", 0, M("2025-12-05T22:00Z")) == ev[2:]


def test_d1_boundary_is_new_york_1700_in_both_dst_regimes():
    assert bucket_end(M("2025-12-08T10:00Z"), "D1") == M("2025-12-08T22:00Z")   # EST
    assert bucket_end(M("2025-12-08T22:00Z"), "D1") == M("2025-12-09T22:00Z")
    assert bucket_end(M("2025-07-08T10:00Z"), "D1") == M("2025-07-08T21:00Z")   # EDT
    assert bucket_end(M("2025-12-08T10:07Z"), "H4") == M("2025-12-08T12:00Z")


# ── 對應規則 ───────────────────────────────────────────
def _pos(**kw):
    p = {"side": "long", "entry_min": M("2025-12-08T10:00Z"), "entry_price": "1.1", "stop": "1.098",
         "initial_stop": "1.097", "one_r": "0.003", "remaining": "1", "seq": 1, "concurrency": 1, "no_stop": False,
         "pyr_size": "1.0", "exits_done": 0, "targets": [{"kind": "target_r", "index": 0, "fraction": "1.0",
                                                           "trigger": "1.106"}],
         "pyramid_add_pending": False, "legs": []}
    p.update(kw)
    return p


def _ev(**kw):
    e = {"positions": [_pos()], "pending": [], "stop_close_confirm": False, "engine_gap": False, "expr_errors": {}}
    e.update(kw)
    return e


def _book(ev, seq=1, as_of="2025-12-08T11:00Z", invalid=None):
    return build_book(ev, spec=_spec(), symbol_spec=SYM, seq=seq, as_of_bar=pd.Timestamp(as_of),
                      valid_until=pd.Timestamp(as_of) + pd.Timedelta(hours=1), recorded_at=pd.Timestamp.now(tz="UTC"),
                      engine_version="fx-next@x", fingerprint={"code_sha256": "c" * 64, "sheet_sha256": "d" * 64},
                      invalid_reason=invalid)


def test_open_position_maps_to_stable_leg_with_risk_basis():
    book, skipped = _book(_ev())
    assert book["status"] == "ok" and skipped == 0 and book["engine"] == "fx_next"
    (leg,) = book["positions"]
    assert leg["leg_id"] == leg_id(M("2025-12-08T10:00Z"), "long", 1) == "20251208T1000Z-L-1"
    assert leg["lots"] is None and leg["state"] == "open"
    assert leg["stop"] == 1.098 and leg["target"] == 1.106 and leg["entry_price"] == 1.1
    rb = leg["risk_basis"]
    assert rb["entry_stop_distance_pips"] == pytest.approx(30.0) and rb["stop_distance_pips"] == pytest.approx(20.0)
    assert book["risk_basis"]["sizing"] == {"mode": "risk", "lots": None, "risk_pct": 1.0}
    validate(book)


def test_pyramid_legs_and_multiple_positions():
    leg2 = _pos(entry_min=M("2025-12-08T10:30Z"), entry_price="1.102", seq=2, pyr_size="2.0", stop="1.099")
    main = _pos(legs=[leg2])
    other = _pos(side="short", entry_min=M("2025-12-08T10:05Z"), entry_price="1.1", stop="1.103",
                 initial_stop="1.103", seq=2, targets=[])
    book, _ = _book(_ev(positions=[other, main]))
    ids = [leg["leg_id"] for leg in book["positions"]]
    assert ids == ["20251208T1000Z-L-1", "20251208T1000Z-L-1.p2", "20251208T1005Z-S-2"]
    assert book["positions"][1]["risk_basis"]["size_factor"] == 2.0
    assert book["positions"][2]["target"] is None


@pytest.mark.parametrize("ev, text", [
    (_ev(pending=[{"side": "long", "price": "1.2"}]), "掛單"),
    (_ev(stop_close_confirm=True), "收市確認"),
    (_ev(engine_gap=True), "缺口"),
    (_ev(positions=[_pos(no_stop=True)]), "不設止蝕"),
    (_ev(positions=[_pos(pyramid_add_pending=True)]), "加倉"),
    (_ev(positions=[_pos(side="buy")]), "方向"),
    (_ev(positions=[_pos(targets=[{"kind": "partial", "index": 0, "fraction": "0.5", "trigger": "1.103"},
                                  {"kind": "target_r", "index": 1, "fraction": "1", "trigger": "1.106"}])]), "分批"),
    (_ev(positions=[_pos(targets=[{"kind": "target_r", "index": 0, "fraction": "1", "trigger": "1.103"},
                                  {"kind": "target_level", "index": 1, "fraction": "1", "trigger": "1.106"}])]), "全平止盈"),
])
def test_ambiguous_state_is_invalid_never_flat(ev, text):
    book, _ = _book(ev)
    assert book["status"] == "invalid" and text in book["invalid_reason"]
    assert book["positions"] is None and book["pending"] is None
    validate(book)


def test_target_never_triggered_is_ignored_and_partial_done_leaves_full_target():
    pos = _pos(remaining="0.5", targets=[{"kind": "target_level", "index": 2, "fraction": "1", "trigger": None},
                                          {"kind": "target_r", "index": 1, "fraction": "1", "trigger": "1.106"}])
    book, _ = _book(_ev(positions=[pos]))
    assert book["positions"][0]["target"] == 1.106 and book["positions"][0]["risk_basis"]["remaining_fraction"] == 0.5


def test_position_entered_before_go_live_is_not_a_target():
    early = _pos(entry_min=M("2025-12-07T21:30Z"))
    book, skipped = _book(_ev(positions=[early]))
    assert book["status"] == "ok" and book["positions"] == [] and skipped == 1


def test_intent_hash_ignores_bar_seq_and_record_time():
    a, _ = _book(_ev(), seq=1, as_of="2025-12-08T11:00Z")
    b, _ = _book(_ev(), seq=2, as_of="2025-12-08T12:00Z")
    assert a["intent_sha256"] == b["intent_sha256"] == intent_sha256(b)
    c, _ = _book(_ev(positions=[_pos(stop="1.0985")]), seq=3, as_of="2025-12-08T13:00Z")
    assert c["intent_sha256"] != a["intent_sha256"]


def test_schema_relaxation_is_fx_next_only():
    book, _ = _book(_ev())
    native = json.loads(json.dumps(book))
    native["engine"] = "native"
    native["intent_sha256"] = intent_sha256(native)
    with pytest.raises(TargetBookError):
        validate(native)              # 我方引擎：已持有的部位仍必須有手數


# ── 假引擎上的 lane：崩潰續跑與記帳口徑 ──────────────────────
class FakeEvaluator:
    """確定性的假引擎：每 5 根 H1 開一筆多單、持有 3 根後以止損平倉。只依數據（through）決定結果。"""
    calls = 0

    def __init__(self, spec):
        self.spec, self.rows, self._t = spec, None, None
        self.info = {"engine_code_sha256": "e" * 64, "pid": 0}

    @property
    def ready(self):
        return self.rows is not None

    def init(self, frame):
        self._t = lane_mod._arrays(frame)[0]
        self.rows = len(self._t)

    def append(self, frame):
        self._t = np.concatenate([self._t, lane_mod._arrays(frame)[0]])
        self.rows = len(self._t)

    def evaluate(self, *, through, go_live, load_start, expect_rows):
        assert expect_rows == self.rows
        FakeEvaluator.calls += 1
        hours = [h for h in range(go_live // 60, through // 60 + 1) if h % 5 == 0 and h * 60 >= go_live]
        trades, positions = [], []
        for n, h in enumerate(hours, 1):
            entry, exit_ = h * 60, h * 60 + 180
            iso = pd.Timestamp(entry * 60, unit="s", tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
            if exit_ <= through:
                trades.append({"入場時間": iso, "方向": "long", "持倉編號": "1", "結果R": "-1",
                               "出場1時間": pd.Timestamp(exit_ * 60, unit="s", tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")})
            elif entry <= through:
                positions.append(_pos(entry_min=entry))
        return {"trades": trades, "positions": positions, "pending": [], "stop_close_confirm": False,
                "engine_gap": False, "expr_errors": {}, "engine_s": 0.0}

    def close(self):
        self.rows = None


def _bars(start, end):
    t = pd.date_range(pd.Timestamp(start, tz="UTC") if pd.Timestamp(start).tzinfo is None else pd.Timestamp(start),
                      pd.Timestamp(end, tz="UTC") if pd.Timestamp(end).tzinfo is None else pd.Timestamp(end),
                      freq="min", inclusive="left")
    t = t[~((t.day_of_week == 5) | ((t.day_of_week == 4) & (t.hour >= 22)) | ((t.day_of_week == 6) & (t.hour < 22)))]
    mid = 1.1 + np.arange(len(t)) * 1e-7
    df = pd.DataFrame({"time": t})
    for side, sgn in (("bid", -1), ("ask", 1)):
        for f in ("open", "high", "low", "close"):
            df[f"{side}_{f}"] = mid + sgn * 0.00005
    return df


class FakeFeed(MarketFeed):
    def __init__(self, history, live):
        super().__init__(None, symbols=config.symbols(), history_dir=Path("/nonexistent"))
        self._hist, self._live = history, live

    def history(self, symbol, start, end):
        h = self._hist[(self._hist["time"] >= start) & (self._hist["time"] < end)].copy()
        h["volume"], h["source"], h["backfill"] = 1.0, "history:test", False
        return lane_mod._norm_bars(h)

    def last_expected_before(self, source, symbol, end):
        return None

    def admit(self, source, symbol, cursor, now):
        part = self._live[(self._live["time"] >= cursor) & (self._live["time"] < now.floor("min"))].copy()
        part["volume"], part["source"], part["backfill"] = 1.0, source, False
        return lane_mod._norm_bars(part), None, "current"


class Crash(BaseException):
    pass


def _run_lane(tmp_path, feed, now, *, crash=None, spec=None):
    spec = spec or _spec()
    recorder = TargetRecorder(tmp_path / "targets")
    lane = FxNextLane(spec, root=tmp_path / "lane", recorder=recorder, feed=feed,
                      evaluator_factory=FakeEvaluator, clock=lambda: pd.Timestamp(now), log=lambda m: None)
    pins = {"revision": spec.upstream_revision, "lock_sha256": spec.lock_sha256}
    while lane.step(pd.Timestamp(now), pins):
        pass
    lane.write_status()
    return lane


def _books(tmp_path, pid="test-unit"):
    rows = [json.loads(x) for x in (tmp_path / "targets" / pid / "targets.jsonl").read_text().splitlines()]
    return [{k: v for k, v in b.items() if k != "recorded_at"} for b in rows]


@pytest.fixture
def fake_market():
    hist = _bars("2025-12-01", "2025-12-06")
    live = _bars("2025-12-07T22:00Z", "2025-12-10")
    return FakeFeed(hist, live)


def test_fake_lane_records_one_book_per_decision_bar(tmp_path, fake_market):
    lane = _run_lane(tmp_path, fake_market, "2025-12-10T00:00Z")
    books = _books(tmp_path)
    assert [b["seq"] for b in books] == list(range(1, len(books) + 1))
    assert len(books) == 50     # 週五 22:00 收的那根（週日開市才落實）+ 週日 23:00 至週二 23:00 的 49 根
    assert books[0]["as_of_bar"] == "2025-12-05T22:00:00+00:00" and books[0]["valid_until"] == "2025-12-07T23:00:00+00:00"
    assert all(b["status"] == "ok" for b in books)
    assert lane.status["trades"] == len(TradeLog(tmp_path / "lane" / "test-unit" / "trades.jsonl").rows) > 0
    # 意圖不變（同一部位、同一止損）⟹ 連續兩份雜湊相同；變了才不同
    same = sum(a["intent_sha256"] == b["intent_sha256"] for a, b in zip(books, books[1:]))
    assert 0 < same < len(books) - 1
    # 狀態檔
    status = json.loads((tmp_path / "lane" / "test-unit" / "status.json").read_text())
    assert status["last_book"]["seq"] == len(books) and status["test"] is True


@pytest.mark.parametrize("point, nth", [("bars_day_written", 2), ("bars_persisted", 1), ("trade_appended", 3),
                                        ("book_appended", 17), ("book_partial", 23), ("trade_appended", 1)])
def test_crash_anywhere_then_restart_gives_identical_books(tmp_path, fake_market, monkeypatch, point, nth):
    ref = tmp_path / "ref"
    _run_lane(ref, fake_market, "2025-12-10T00:00Z")
    expected = _books(ref)
    crashed = tmp_path / "crashed"
    lane_mod._CRASH_COUNTS.clear()
    monkeypatch.setenv("FX_FXNEXT_CRASH_AT", f"{point}:{nth}")

    def die(*_a, **_k):
        raise Crash()
    monkeypatch.setattr(lane_mod.os, "kill", die)
    with pytest.raises(Crash):
        _run_lane(crashed, fake_market, "2025-12-10T00:00Z")
    monkeypatch.delenv("FX_FXNEXT_CRASH_AT")
    if point == "book_partial":
        raw = (crashed / "targets" / "test-unit" / "targets.jsonl").read_bytes()
        assert not raw.endswith(b"\n"), "注入點應留下半行"
    _run_lane(crashed, fake_market, "2025-12-10T00:00Z")
    assert _books(crashed) == expected
    a = (ref / "lane" / "test-unit" / "trades.jsonl").read_text().splitlines()
    b = (crashed / "lane" / "test-unit" / "trades.jsonl").read_text().splitlines()
    assert [json.loads(x)["key"] for x in a] == [json.loads(x)["key"] for x in b]


def test_incremental_polling_equals_single_catch_up(tmp_path, fake_market):
    _run_lane(tmp_path / "once", fake_market, "2025-12-10T00:00Z")
    for now in pd.date_range("2025-12-07T21:00Z", "2025-12-10T00:00Z", freq="37min"):
        _run_lane(tmp_path / "poll", fake_market, now)
    _run_lane(tmp_path / "poll", fake_market, "2025-12-10T00:00Z")
    assert _books(tmp_path / "poll") == _books(tmp_path / "once")


def test_recompute_difference_makes_book_invalid_and_keeps_ledger(tmp_path, fake_market):
    _run_lane(tmp_path, fake_market, "2025-12-08T12:00Z")
    log = tmp_path / "lane" / "test-unit" / "trades.jsonl"
    first = json.loads(log.read_text().splitlines()[0])
    first["row"]["結果R"] = "9"
    lines = log.read_text().splitlines()
    lines[0] = json.dumps(first, ensure_ascii=False)
    log.write_text("\n".join(lines) + "\n")
    before = log.read_text()
    _run_lane(tmp_path, fake_market, "2025-12-08T14:00Z")
    books = _books(tmp_path)
    assert books[-1]["status"] == "invalid" and "不同" in books[-1]["invalid_reason"]
    assert log.read_text() == before


def test_pin_mismatch_pauses_without_books(tmp_path, fake_market):
    spec = _spec()
    lane = FxNextLane(spec, root=tmp_path / "lane", recorder=TargetRecorder(tmp_path / "targets"), feed=fake_market,
                      evaluator_factory=FakeEvaluator, log=lambda m: None)
    assert lane.step(pd.Timestamp("2025-12-10T00:00Z"), {"revision": "f" * 40, "lock_sha256": spec.lock_sha256}) == 0
    assert lane.status["state"] == "paused" and "REVISION" in lane.status["reason"]
    assert not (tmp_path / "targets" / "test-unit" / "targets.jsonl").exists()


def test_waits_until_go_live_and_refuses_changed_go_live(tmp_path, fake_market):
    lane = _run_lane(tmp_path, fake_market, "2025-12-07T21:00Z")
    assert lane.status["state"] == "waiting"
    _run_lane(tmp_path, fake_market, "2025-12-08T02:00Z")
    moved = _run_lane(tmp_path, fake_market, "2025-12-08T05:00Z",
                      spec=_spec(go_live=pd.Timestamp("2025-12-08T00:00Z")))
    assert moved.status["state"] == "paused" and "go_live_utc" in moved.status["reason"]


def test_market_feed_admission_stops_at_unconfirmed_gap(tmp_path):
    store = LiveStore(tmp_path / "live")
    t = pd.date_range("2025-12-08T10:00Z", periods=30, freq="min")
    t = t.delete(10)                                     # 10:10 缺一根，接收端沒確認為券商無報價
    rows = pd.DataFrame({"time": t, "recv_time": t + pd.Timedelta(seconds=5), "backfill": False, "ticks": 3})
    for c in lane_mod.QUOTE_COLS:
        rows[c] = 1.1
    store.write("unit-src", "EURUSD", rows)
    feed = MarketFeed(store, symbols=config.symbols(), history_dir=tmp_path)
    got, gap, state = feed.admit("unit-src", "EURUSD", pd.Timestamp("2025-12-08T10:00Z"),
                                 pd.Timestamp("2025-12-08T10:31Z"))
    assert state == "gap" and gap == pd.Timestamp("2025-12-08T10:10Z") and len(got) == 10
    assert got["volume"].tolist() == [3.0] * 10


def test_cli_status_runs_without_lane(tmp_path, capsys):
    from fx.cli import main
    main(["live", "fxnext", "status"])
    out = capsys.readouterr().out
    assert "test-fxnext-h1sma-eurusd［測試］" in out and "未運行" in out


# ── 代碼審查 12-01 第 13 條與 fx-next 輕項 ─────────────────────
def test_committed_registry_pins_full_engine_code_sha():
    (spec,) = load_registry()
    assert spec.engine_code_sha256 and len(spec.engine_code_sha256) == 64
    books = config.ROOT / "data" / "live_targets" / spec.id / "targets.jsonl"
    if books.is_file():                                   # 只讀：最近一份目標的引擎碼就是登記的那個
        last = json.loads(books.read_bytes().rstrip(b"\n").rsplit(b"\n", 1)[-1])
        assert last["strategy_fingerprint"]["code_sha256"] == spec.engine_code_sha256


def test_registry_engine_code_pin_is_validated(tmp_path):
    up = {"revision": "a" * 40, "lock_sha256": "b" * 64}
    path = _write_registry(tmp_path, [
        _entry(id="test-pinned", upstream=dict(up, engine_code_sha256="c" * 64)),
        _entry(id="test-unpinned", upstream=up),
        _entry(id="test-badpin", upstream=dict(up, engine_code_sha256="C" * 64)),
        _entry(id="prod-unpinned", test=False, upstream=up),
        _entry(id="prod-pinned", test=False, upstream=dict(up, engine_code_sha256="c" * 64))])
    specs = {s.id: s for s in load_registry(path)}
    assert specs["test-pinned"].problem is None and specs["test-pinned"].engine_code_sha256 == "c" * 64
    assert specs["test-unpinned"].problem is None and specs["test-unpinned"].engine_code_sha256 is None
    assert "engine_code_sha256" in specs["test-badpin"].problem
    assert "正式管道須釘" in specs["prod-unpinned"].problem
    assert specs["prod-pinned"].problem is None


class _Info(FakeEvaluator):
    extra: dict = {}

    def __init__(self, spec):
        super().__init__(spec)
        self.info = dict(self.info, **self.extra)


def _lane_with(tmp_path, fake_market, spec, factory):
    return FxNextLane(spec, root=tmp_path / "lane", recorder=TargetRecorder(tmp_path / "targets"), feed=fake_market,
                      evaluator_factory=factory, log=lambda m: None)


def test_worker_engine_code_mismatch_pauses_the_pipeline_without_books(tmp_path, fake_market):
    spec = _spec(engine_code_sha256="f" * 64)                         # FakeEvaluator 回報 "e" * 64
    lane = _lane_with(tmp_path, fake_market, spec, FakeEvaluator)
    pins = {"revision": spec.upstream_revision, "lock_sha256": spec.lock_sha256}
    assert lane.step(pd.Timestamp("2025-12-10T00:00Z"), pins) == 0
    assert lane.status["state"] == "paused" and "引擎碼" in lane.status["reason"]
    assert lane.evaluator is None
    assert not (tmp_path / "targets" / "test-unit" / "targets.jsonl").exists()
    ok = _lane_with(tmp_path / "ok", fake_market, _spec(engine_code_sha256="e" * 64), FakeEvaluator)
    assert ok.step(pd.Timestamp("2025-12-10T00:00Z"), pins) > 0 and ok.status["state"] == "current"


def test_worker_venv_not_matching_lock_pauses_the_pipeline(tmp_path, fake_market):
    class BadLock(_Info):
        extra = {"lock_check": {"ok": False, "problems": ["numpy 已裝 2.1.0，鎖定 2.0.2"]}}
    spec = _spec()
    lane = _lane_with(tmp_path, fake_market, spec, BadLock)
    assert lane.step(pd.Timestamp("2025-12-10T00:00Z"), {"revision": spec.upstream_revision,
                                                          "lock_sha256": spec.lock_sha256}) == 0
    assert lane.status["state"] == "paused" and "requirements.lock" in lane.status["reason"]
    assert "numpy" in lane.status["reason"]


def test_worker_lock_check_compares_installed_packages(tmp_path):
    import importlib.util
    from importlib import metadata
    path = config.ROOT / "src" / "fx" / "external" / "fx_next_live_worker.py"
    sp = importlib.util.spec_from_file_location("_fxn_live_worker_probe", path)
    mod = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(mod)
    lock = tmp_path / "requirements.lock"
    lock.write_text(f"# 註解\npytest=={metadata.version('pytest')}\nold-only==1.0 ; python_version < \"3.0\"\n",
                    encoding="utf-8")
    assert mod.lock_check(lock) == {"ok": True, "checked": 1, "problems": []}
    lock.write_text("pytest==0.0.1\nno-such-package-xyz==1.0\nweird==1 ; sys_platform == 'x'\n", encoding="utf-8")
    got = mod.lock_check(lock)
    assert not got["ok"] and len(got["problems"]) == 3
    assert not mod.lock_check(tmp_path / "missing.lock")["ok"]


def test_mapping_that_fails_book_validation_records_an_invalid_book(monkeypatch):
    from fx.live import fx_next_map
    monkeypatch.setattr(fx_next_map, "map_positions",
                        lambda *a, **k: ([{"leg_id": "bad", "side": "long"}], [], 0))
    book, _ = _book(_ev())                                             # 以前在這裡拋 TargetBookError
    assert book["status"] == "invalid" and "校驗不合格" in book["invalid_reason"]
    assert book["positions"] is None and book["pending"] is None
    validate(book)


def test_lane_keeps_going_when_a_mapping_fails_validation(tmp_path, fake_market, monkeypatch):
    from fx.live import fx_next_map
    real = fx_next_map.map_positions
    monkeypatch.setattr(fx_next_map, "map_positions",
                        lambda ev, **k: ([{"leg_id": "bad"}], [], 0) if ev["positions"] else real(ev, **k))
    _run_lane(tmp_path, fake_market, "2025-12-10T00:00Z")
    books = _books(tmp_path)
    assert len(books) == 50 and any(b["status"] == "invalid" for b in books)   # 沒卡在同一根判定根
    assert any(b["status"] == "ok" for b in books)


def test_fx_next_pipeline_named_like_a_shadow_pipeline_is_paused(tmp_path, fake_market):
    shadow = tmp_path / "shadow"
    (shadow / "test-unit").mkdir(parents=True)
    spec = _spec()
    lane = _lane_with(tmp_path, fake_market, spec, FakeEvaluator)
    lane_mod._mark_collisions([lane], {"shadow": {"directory": str(shadow)}})
    assert lane.step(pd.Timestamp("2025-12-10T00:00Z"), {"revision": spec.upstream_revision,
                                                          "lock_sha256": spec.lock_sha256}) == 0
    assert lane.status["state"] == "paused" and "撞名" in lane.status["reason"]
    assert not (tmp_path / "targets" / "test-unit" / "targets.jsonl").exists()
