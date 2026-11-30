"""掛單、分批止盈、加倉的端到端驗收（slow；需要 fx-next venv 與上游原始碼，不在即略過）。

每條上游人造規則（worker/fxworker/fpprobe_data/rules，只讀）：
1. 用上游黃金樣本的人造行情，以真進程跑 lane（``fx live fxnext run --once``）產生目標持倉單序列；
2. 用同一段分鐘跑離線第二後端（fx_next_backend，一次跑完）得到逐筆交易；
3. 把目標序列逐分鐘重放在 M1 級模擬券商上（book_replay：網關同一個補差函數，含重錨、分批、oco、到期），
   與離線交易逐筆對照：方向、入場判定 K 線、加倉次數、分批出場段數、最後出場的判定 K 線、進出場價差。

| 規則 | 用到的能力 |
|---|---|
| synth_h1_stoporder_xauusd | stop_order 整日掛單（oco）、fixed_distance 止損、target_r |
| synth_t268_extreme_partials_xauusd | partial k=1 半倉、分批後才啟動的極值移動止蝕 |
| synth_t268_pyramid_own_eurusd | 金字塔 stop_order 加倉（各腿自算止蝕）、條件出場 |
| synth_t268_pyramid_unified_xauusd | 金字塔 next_open 加倉、全組統一止蝕、風險上限 |

報價口徑：回放的賣價照引擎「正常檔」取 max(資料賣價, 買價 + 正常點差)（上游 buy_side_bars；點差讀上游品種檔），
兩邊看同一份報價——否則空單止損、多單入場的觸發會差在引擎自加的點差下限上（那是成本模型，不是表達問題）。

已知的殘差（逐條印出；只容許這幾類）：
- 收市確認的市價入場、條件出場、引擎在判定根之後才落實的改動：回放在目標生效那一分鐘（m_B 的下一分鐘）執行，
  引擎在 m_B 執行 ⟹ 價差是一分鐘的行情變動（不是表達問題）；
- 週末缺口之後第一根：引擎在 m_B 才決策、下一分鐘成交 ⟹ 目標晚一根判定 K 線才列出（P2 既有口徑）；
- 引擎在 m_B 之後才決策的市價入場、又在下一個 m_B 之前出場（例如條件出場那一分鐘 continue，下一分鐘才判新信號）：
  每根判定 K 線取樣一次的目標看不到它（P2 既有口徑，與掛單無關）；
- 數據結尾仍持有（離線剔除）的部位：只有回放有。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest
import yaml

from fx.bridge.livestore import LiveStore
from fx.data import config, store
from fx.external import fx_next_backend as fnb
from fx.live.book_replay import compare, executed_trades, offline_trades, replay
from fx.live.fx_next_equivalence import compare_with_offline, lane_bars, offline_run
from fx.live.fx_next_lane import PRICE_FIELDS, _arrays, decision_events
from fx.live.fx_next_registry import load_registry, sha256_file, upstream_pins
from fx.live.target_book import decode_book

pytestmark = pytest.mark.slow
CFG = fnb.backend_settings()
GO_LIVE = "2025-11-30T22:00:00+00:00"          # 紐約週日 17:00
NOW = "2025-12-13T00:00:00+00:00"
RULES = {
    "stoporder": ("synth_h1_stoporder_xauusd.yaml", "XAUUSD", "GOLDEN_SYNTH_H1_SO-BASE"),
    "partials": ("synth_t268_extreme_partials_xauusd.yaml", "XAUUSD", "GOLDEN_SYNTH_T268_EXT-BASE"),
    "pyr_own": ("synth_t268_pyramid_own_eurusd.yaml", "EURUSD", "GOLDEN_SYNTH_T268_PYR_OWN-BASE"),
    "pyr_unified": ("synth_t268_pyramid_unified_xauusd.yaml", "XAUUSD", "GOLDEN_SYNTH_T268_PYR_UNI-BASE"),
}
_SYNTH = """
import sys
sys.path.insert(0, sys.argv[1])
import synth_market
synth_market.write(sys.argv[2], sys.argv[3], "2025-11-01", "2025-12-12T22:00:00", 11)
"""


def _run_lane(root: Path, key: str):
    name, symbol, version = RULES[key]
    rule = Path(CFG["upstream_root"]) / "worker" / "fxworker" / "fpprobe_data" / "rules" / name
    done = subprocess.run([str(CFG["venv_python"]), "-B", "-c", _SYNTH, str(CFG["upstream_root"] / "tests" / "golden"),
                           str(root / "raw"), symbol], capture_output=True, text=True, timeout=600,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())})
    assert done.returncode == 0, done.stderr[-2000:]
    frames = [pd.read_parquet(p) for p in sorted((root / "raw" / "data" / symbol).glob("*.parquet"))]
    df = pd.concat(frames, ignore_index=True).rename(columns={"time_utc": "time"})
    df["time"] = pd.to_datetime(df["time"], utc=True)
    go = pd.Timestamp(GO_LIVE)
    hist = df[df["time"] < go].copy()
    hist["source"] = "synthetic"
    store.merge_write(root / "data", symbol, hist)
    live = df[df["time"] >= go].copy().rename(columns={"volume": "ticks"})
    live["recv_time"] = live["time"] + pd.Timedelta(seconds=61)
    live["backfill"] = False
    LiveStore(root / "live").write("unit-src", symbol, live)
    pins = upstream_pins(CFG["upstream_root"])
    pid = f"test-e2e-{key.replace('_', '-')}"
    reg = root / "registry.yaml"
    reg.write_text(yaml.safe_dump({"schema_version": 1, "pipelines": [{
        "id": pid, "test": True, "strategy": f"e2e_{key}", "rule": str(rule), "rule_sha256": sha256_file(rule),
        "version": version, "symbol": symbol, "source": "unit-src", "decision_timeframe": "H1",
        "go_live_utc": GO_LIVE, "warmup_days": 25,
        "upstream": {"revision": pins["revision"], "lock_sha256": pins["lock_sha256"]}}]}), encoding="utf-8")
    env = dict(os.environ)
    env.update(FX_FXNEXT_LIVE_DIR=str(root / "lane"), FX_LIVE_TARGETS_DIR=str(root / "targets"),
               FX_DATA_DIR=str(root / "data"), FX_LIVE_DIR=str(root / "live"),
               FX_BRIDGE_STATE=str(root / "no-bridge-state.json"))
    env.pop("FX_FXNEXT_CRASH_AT", None)
    done = subprocess.run([sys.executable, "-m", "fx", "live", "fxnext", "run", "--once", "--now", NOW,
                           "--registry", str(reg)], env=env, cwd=str(config.ROOT), capture_output=True, text=True,
                          timeout=3600)
    assert done.returncode == 0, done.stderr[-3000:]
    spec = load_registry(reg)[0]
    books = [decode_book(line) for line in (root / "targets" / pid / "targets.jsonl").read_text(
        encoding="utf-8").splitlines() if line.strip()]
    return spec, books, lane_bars(root / "lane" / pid), (root / "lane" / pid, root / "targets" / pid / "targets.jsonl")


@pytest.fixture(scope="module", params=sorted(RULES))
def outcome(request, tmp_path_factory):
    if not fnb.availability()["ready"]:
        pytest.skip("fx-next 第二後端不可用")
    key = request.param
    spec, books, bars, paths = _run_lane(tmp_path_factory.mktemp(key), key)
    minutes = _arrays(bars[["time", *PRICE_FIELDS]])[0]
    events = decision_events(minutes, spec.timeframe, int(spec.go_live.timestamp() // 60), None)
    through_of = {pd.Timestamp(b * 60, unit="s", tz="UTC").isoformat(): m for b, m, _ in events}
    last = max(through_of[b["as_of_bar"]] for b in books)
    cutoff = pd.Timestamp(last * 60, unit="s", tz="UTC")
    run, _res = offline_run(spec, bars, config.settings())
    floor = _normal_spread(spec.symbol)
    symbol = spec.symbol
    digits = 5 if symbol == "EURUSD" else 2
    r = replay(books, bars[bars["time"] <= cutoff], through_of, symbol=symbol, digits=digits, point=10 ** -digits,
               start=spec.go_live, ask_floor=floor)
    rep = compare(offline_trades(run, spec.go_live), executed_trades(r), timeframe=spec.timeframe, cutoff=cutoff)
    return {"key": key, "spec": spec, "books": books, "bars": bars, "replay": r, "report": rep, "cutoff": cutoff,
            "through": sorted(through_of.values()), "floor": floor, "paths": paths,
            "dropped": int((run.get("diagnostics") or {}).get("end_of_data_dropped", 0))}


def _normal_spread(symbol: str) -> float:
    """上游品種檔的正常點差（價格單位），由 venv 讀（不 import 上游套件）。"""
    code = ("from fx.core.costs import engine_files\nfrom fx.core.engine import fx_engine\n"
            f"p = fx_engine.load_profiles(engine_files.instruments_file())['{symbol}']\n"
            "print(repr(float(p.spread_pips_normal * p.pip_size)))")
    done = subprocess.run([str(CFG["venv_python"]), "-B", "-c", code], capture_output=True, text=True, timeout=120,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home()),
                               "PYTHONPATH": str(Path(CFG["upstream_root"]) / "src")})
    assert done.returncode == 0, done.stderr[-2000:]
    return float(done.stdout.strip())


def _spread_at(bars, t):
    row = bars[bars["time"] == pd.Timestamp(t)]
    if row.empty:
        return None
    return float(row["ask_open"].iloc[0] - row["bid_open"].iloc[0])


def _minute_range(bars, t):
    row = bars[bars["time"] == pd.Timestamp(t)]
    if row.empty:
        return 0.0
    return float(max(row["ask_high"].iloc[0], row["bid_high"].iloc[0]) - min(row["ask_low"].iloc[0], row["bid_low"].iloc[0]))


@pytest.mark.skipif(not fnb.availability()["ready"], reason="fx-next 第二後端不可用")
def test_replayed_trades_match_offline_backtest(outcome):
    rep, bars, key = outcome["report"], outcome["bars"], outcome["key"]
    books = outcome["books"]
    lines = [f"\n[{key}] 目標 {len(books)} 份（無效 {sum(b['status'] != 'ok' for b in books)}）、離線 {rep['offline']} 筆、"
             f"回放 {rep['replayed']} 筆、逐筆一致 {rep['matched']}、期末仍持有（離線剔除）{outcome['dropped']}"]
    assert all(b["status"] == "ok" for b in books), [b["invalid_reason"] for b in books if b["status"] != "ok"][:3]
    residual, only_replay = [], 0
    for row in rep["rows"]:
        o, h = row["offline"], row["replayed"]
        if o is None:
            # 只有回放有：只容許「數據結尾仍持有」（離線剔除）
            assert h["open"], row
            only_replay += 1
            lines.append(f"  期末仍持有 {h['entry_time']} {h['side']}")
            continue
        if h is None:
            # 回放沒有：只容許「m_B 之後才進場、下一個 m_B 之前已出場」（取樣看不到）
            k = next(i for i, m in enumerate(outcome["through"]) if m * 60 >= o["entry_time"].timestamp())
            m_in, m_next = outcome["through"][k - 1], outcome["through"][k]
            assert o["entry_time"].timestamp() > m_in * 60 and o["exits"] and \
                o["exits"][-1]["time"].timestamp() <= m_next * 60, row
            residual.append(f"  殘差 {o['entry_time']} {o['side']}：判定根之後才進場、下一根之前已出場，目標取樣看不到")
            continue
        tol_entry = (_spread_at(bars, o["entry_time"]) or 0) + _minute_range(bars, o["entry_time"]) + 1e-9
        assert row["entry_diff"] <= tol_entry, (row, tol_entry)
        for d, e in zip(row["exit_diffs"], o["exits"]):
            tol = (_spread_at(bars, e["time"]) or 0) + _minute_range(bars, e["time"]) + 1e-9
            assert d <= tol, (row, d, tol)
        late = row["why"] == ["入場晚一根判定 K 線"] and h["entry_time"].weekday() in (6, 0)
        assert row["ok"] or late, row
        if not row["ok"]:
            residual.append(f"  殘差 {o['entry_time']} {o['side']}：{row['why']}（週末缺口後第一根，P2 既有口徑）")
        lines.append(f"  {o['entry_time']} {o['side']} 加倉 {o['adds']} 出場 {len(o['exits'])} 段｜回放入場差 "
                     f"{row['entry_diff']:.5f} 出場差 {[round(x, 5) for x in row['exit_diffs']]} 重錨 {h['reanchors']}")
    print("\n".join(lines + residual))
    assert rep["offline"] >= 1 and only_replay <= outcome["dropped"]
    assert len(residual) <= max(1, rep["offline"] // 4), residual        # 殘差只能是少數


@pytest.mark.skipif(not fnb.availability()["ready"], reason="fx-next 第二後端不可用")
def test_books_use_the_new_expressions(outcome):
    """各規則確實走到了要驗的表達（防假綠）：掛單、分批各段、加倉掛單／加倉腿。"""
    books, key = outcome["books"], outcome["key"]
    pend = [leg for b in books for leg in b["pending"] or []]
    pos = [leg for b in books for leg in b["positions"] or []]
    if key == "stoporder":
        assert pend and all(leg["risk_basis"].get("anchor") and leg["risk_basis"].get("oco") for leg in pend)
        assert any(leg["leg_id"].endswith("-o") for leg in pos)
        assert any(f["op"] == "trigger" for f in outcome["replay"].fills)
    elif key == "partials":
        assert any(leg["leg_id"].endswith(":x0") for leg in pos) and any(leg["leg_id"].endswith(":r") for leg in pos)
        assert any(f["op"] == "tp" and f["leg_id"].endswith(":x0") for f in outcome["replay"].fills)
    elif key == "pyr_own":
        assert any(".p" in leg["leg_id"] and leg["risk_basis"].get("parent") for leg in pend)
        assert any(f["op"] == "trigger" and ".p" in f["leg_id"] for f in outcome["replay"].fills)
    else:
        assert any(".p" in leg["leg_id"] and leg["risk_basis"].get("parent") for leg in pos)


@pytest.mark.skipif(not fnb.availability()["ready"], reason="fx-next 第二後端不可用")
def test_lane_holdings_still_equal_offline(outcome):
    """P2 的逐筆一致（交易逐欄相同、每份目標的主倉＝離線當時持有）在新表達下照樣成立。"""
    lane_dir, targets = outcome["paths"]
    report = compare_with_offline(outcome["spec"], lane_dir=lane_dir, targets_path=targets)
    assert report["ok"], report
    print(f"\n[{outcome['key']}] P2 逐筆一致：目標 {report['books']}、持倉 leg {report['legs_checked']}、"
          f"交易 {report['lane_trades']}")


@pytest.mark.skipif(not fnb.availability()["ready"], reason="fx-next 第二後端不可用")
def test_paper_compare_no_longer_reports_unexpressible(outcome, tmp_path):
    """P5 逐筆對照（基準＝同一段數據的離線回測）：掛單、分批、加倉不再是「無法表達」；分批併回一筆、加倉次數一致。"""
    from fx.live import paper_compare as pc
    spec, bars = outcome["spec"], outcome["bars"]
    lane_dir, _targets = outcome["paths"]
    minutes = _arrays(bars[["time", *PRICE_FIELDS]])[0]
    events = decision_events(minutes, spec.timeframe, int(spec.go_live.timestamp() // 60), None)
    through_of = {pd.Timestamp(b * 60, unit="s", tz="UTC"): pd.Timestamp(m * 60, unit="s", tz="UTC")
                  for b, m, _ in events}
    spread = (bars.set_index("time")["ask_open"] - bars.set_index("time")["bid_open"])

    def spread_at(t):
        v = spread.get(pd.Timestamp(t).floor("min"))
        return None if v is None or pd.isna(v) else float(v)

    refs, meta = pc.offline_reference(spec, bars, config.settings())
    rep = pc.compare(pipeline=spec.id, strategy_id=spec.strategy_id, timeframe=spec.timeframe,
                     pip=float(config.symbols()[spec.symbol]["pip_size"]), start=spec.go_live, now=pd.Timestamp(NOW),
                     books=outcome["books"], lane_exits=pc._lane_exits(lane_dir / "trades.jsonl"),
                     through_of=through_of, spread_at=spread_at, reference=refs, reference_meta=meta,
                     paper_fills=[], out_dir=tmp_path)
    cats = [m["category"] for m in rep["mismatches"]]
    assert "無法表達" not in cats, rep["mismatches"]
    allrows = [json.loads(line) for line in (tmp_path / "trades.jsonl").read_text(encoding="utf-8").splitlines()]
    rows = [r for r in allrows if r["lane"] and r["reference"]]
    assert rows
    adds = [(r["lane"]["pyramid_adds"], r["reference"]["pyramid_adds"]) for r in rows]
    assert all(a == b for a, b in adds), adds
    if outcome["key"] == "partials":
        assert any(r["lane"]["partial_closes"] >= 1 for r in rows)
    print(f"\n[{outcome['key']}] P5 對照：{len(rows)} 筆兩邊都有、不一致 {len(rep['mismatches'])}："
          f"{sorted(set((m['check'], m['category']) for m in rep['mismatches']))}")
