"""實盤並軌 P2 驗收（slow；需要 fx-next venv 與上游原始碼，不在即略過）。

用上游黃金樣本的人造行情（tests/golden/synth_market.py，經 venv 產生；不讀任何真實行情）：
上線前一段寫成倉庫歷史 M1（暖機），上線後一段寫成 MT4 實時存儲（LiveStore），以真進程跑
``python -m fx live fxnext run --once``（真長駐工作端），然後：

(a) lane 記下的逐筆交易與每份目標的持倉 ＝ 離線第二後端（fx_next_backend.run_rule_yaml）在同一份數據上的結果；
(b) 在多個寫入點注入 kill -9（含寫到一半的半行、工作端被殺）以及按時間隨機 SIGKILL，重啟後目標序列與不中斷
    的一次運行逐份相同（seq 連續、無重複、無缺）；交易記錄相同；
(c) 每份目標都通過格式校驗；意圖不變時雜湊不變。
"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd
import pytest
import yaml

from fx.bridge.livestore import LiveStore
from fx.data import config, store
from fx.external import fx_next_backend as fnb
from fx.live.fx_next_equivalence import compare_with_offline
from fx.live.fx_next_registry import load_registry, sha256_file, upstream_pins
from fx.live.target_book import decode_book

pytestmark = pytest.mark.slow
CFG = fnb.backend_settings()
needs_backend = pytest.mark.skipif(not fnb.availability()["ready"], reason="fx-next 第二後端 venv 或上游原始碼不存在")
RULE = config.ROOT / "config" / "fx_next_rules" / "golden_synth_h1_sma_eurusd.yaml"
GO_LIVE = "2025-12-07T22:00:00+00:00"          # 紐約週日 17:00（交易日分界）
NOW = "2025-12-13T00:00:00+00:00"
PID = "test-synth-h1sma"

_SYNTH = """
import sys
sys.path.insert(0, sys.argv[1])
import synth_market
synth_market.write(sys.argv[2], "EURUSD", "2025-11-01", "2025-12-12T22:00:00", 11)
"""


@pytest.fixture(scope="module")
def market(tmp_path_factory):
    if not fnb.availability()["ready"]:
        pytest.skip("fx-next 第二後端不可用")
    root = tmp_path_factory.mktemp("synth")
    done = subprocess.run([str(CFG["venv_python"]), "-B", "-c", _SYNTH, str(CFG["upstream_root"] / "tests" / "golden"),
                           str(root / "raw")], capture_output=True, text=True, timeout=600,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())})
    assert done.returncode == 0, done.stderr[-2000:]
    frames = [pd.read_parquet(p) for p in sorted((root / "raw" / "data" / "EURUSD").glob("*.parquet"))]
    df = pd.concat(frames, ignore_index=True).rename(columns={"time_utc": "time"})
    df["time"] = pd.to_datetime(df["time"], utc=True)
    go = pd.Timestamp(GO_LIVE)
    hist = df[df["time"] < go].copy()
    hist["source"] = "synthetic"
    store.merge_write(root / "data", "EURUSD", hist)
    live = df[df["time"] >= go].copy().rename(columns={"volume": "ticks"})
    live["recv_time"] = live["time"] + pd.Timedelta(seconds=61)
    live["backfill"] = False
    LiveStore(root / "live").write("unit-src", "EURUSD", live)
    pins = upstream_pins(CFG["upstream_root"])
    reg = root / "registry.yaml"
    reg.write_text(yaml.safe_dump({"schema_version": 1, "pipelines": [{
        "id": PID, "test": True, "strategy": "golden_synth_h1_sma", "rule": str(RULE),
        "rule_sha256": sha256_file(RULE), "version": "GOLDEN_SYNTH_H1_SMA-BASE", "symbol": "EURUSD",
        "source": "unit-src", "decision_timeframe": "H1", "go_live_utc": GO_LIVE, "warmup_days": 30,
        "upstream": {"revision": pins["revision"], "lock_sha256": pins["lock_sha256"]}}]}), encoding="utf-8")
    return {"root": root, "registry": reg, "minutes": len(df)}


def _env(market, work: Path, crash=None):
    env = dict(os.environ)
    env.update(FX_FXNEXT_LIVE_DIR=str(work / "lane"), FX_LIVE_TARGETS_DIR=str(work / "targets"),
               FX_DATA_DIR=str(market["root"] / "data"), FX_LIVE_DIR=str(market["root"] / "live"),
               FX_BRIDGE_STATE=str(work / "no-bridge-state.json"))
    env.pop("FX_FXNEXT_CRASH_AT", None)
    if crash:
        env["FX_FXNEXT_CRASH_AT"] = crash
    return env


def _cmd(market):
    return [sys.executable, "-m", "fx", "live", "fxnext", "run", "--once", "--now", NOW,
            "--registry", str(market["registry"])]


def _run(market, work: Path, crash=None):
    return subprocess.run(_cmd(market), env=_env(market, work, crash), cwd=str(config.ROOT), capture_output=True,
                          text=True, timeout=1800)


def _books(work: Path):
    path = work / "targets" / PID / "targets.jsonl"
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        book = decode_book(line)                       # (c) 每份都通過格式校驗
        book.pop("recorded_at")
        out.append(book)
    return out


def _trades(work: Path):
    return (work / "lane" / PID / "trades.jsonl").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def reference(market, tmp_path_factory):
    work = tmp_path_factory.mktemp("reference")
    started = time.monotonic()
    done = _run(market, work)
    assert done.returncode == 0, done.stderr[-3000:]
    status = json.loads((work / "lane" / PID / "status.json").read_text(encoding="utf-8"))
    return {"work": work, "books": _books(work), "trades": _trades(work), "status": status,
            "wall_s": time.monotonic() - started}


@needs_backend
def test_a_lane_equals_offline_second_backend(market, reference):
    spec = load_registry(market["registry"])[0]
    report = compare_with_offline(spec, lane_dir=reference["work"] / "lane" / PID,
                                  targets_path=reference["work"] / "targets" / PID / "targets.jsonl")
    assert report["ok"], report
    assert report["books"] >= 100 and report["lane_trades"] >= 2 and report["legs_checked"] >= 5
    st = reference["status"]
    print(f"\n[P2-a] 目標 {report['books']} 份、逐筆交易 {report['lane_trades']} 筆、持倉 leg {report['legs_checked']} 個"
          f"（期末仍持有 {len(report['open_at_end_lane'])}）與離線第二後端相同；單次重跑 最長 {st['max_cycle_s']} 秒、"
          f"最近 {st['last_cycle_s']} 秒；整段 {reference['wall_s']:.1f} 秒")


@needs_backend
def test_c_books_validate_and_intent_is_stable(reference):
    books = reference["books"]
    assert [b["seq"] for b in books] == list(range(1, len(books) + 1))
    assert all(b["status"] == "ok" and b["engine"] == "fx_next" for b in books)
    same_state = [(a, b) for a, b in zip(books, books[1:]) if a["positions"] == b["positions"]]
    assert same_state and all(a["intent_sha256"] == b["intent_sha256"] for a, b in same_state)
    changed = [(a, b) for a, b in zip(books, books[1:]) if a["positions"] != b["positions"]]
    assert changed and all(a["intent_sha256"] != b["intent_sha256"] for a, b in changed)
    assert any(b["positions"] for b in books) and any(not b["positions"] for b in books)


@needs_backend
@pytest.mark.parametrize("crash", ["bars_day_written:2", "bars_persisted:1", "trade_appended:2",
                                   "book_appended:37", "book_partial:61", "worker_kill:45"])
def test_b_kill9_injection_then_restart_is_identical(market, reference, tmp_path, crash):
    first = _run(market, tmp_path, crash)
    if crash.startswith("worker_kill"):
        assert first.returncode == 0, first.stderr[-3000:]      # 驅動端自己重啟工作端，一輪就跑完
        status = json.loads((tmp_path / "lane" / PID / "status.json").read_text(encoding="utf-8"))
        assert status["worker_restarts"] == 1
    else:
        assert first.returncode == -signal.SIGKILL, first.stderr[-3000:]
        if crash.startswith("book_partial"):
            assert not (tmp_path / "targets" / PID / "targets.jsonl").read_bytes().endswith(b"\n")
        second = _run(market, tmp_path)
        assert second.returncode == 0, second.stderr[-3000:]
    assert _books(tmp_path) == reference["books"]
    assert _trades(tmp_path).splitlines() == reference["trades"].splitlines()


@needs_backend
def test_b_random_time_sigkill_twice_then_restart_is_identical(market, reference, tmp_path):
    targets = tmp_path / "targets" / PID / "targets.jsonl"
    for threshold in (25, 80):
        proc = subprocess.Popen(_cmd(market), env=_env(market, tmp_path), cwd=str(config.ROOT),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline and proc.poll() is None:
            if targets.exists() and len(targets.read_bytes().splitlines()) >= threshold:
                break
            time.sleep(0.05)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)
    done = _run(market, tmp_path)
    assert done.returncode == 0, done.stderr[-3000:]
    assert _books(tmp_path) == reference["books"]
    assert _trades(tmp_path).splitlines() == reference["trades"].splitlines()
