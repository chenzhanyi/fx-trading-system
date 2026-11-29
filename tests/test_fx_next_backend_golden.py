"""fx-next 原引擎第二後端：黃金等價（真跑獨立 venv；venv 或上游原始碼不在即略過）。

每個合成樣本兩條路：
A. 上游自己的黃金執行器（tests/golden/engine_golden.run_new，fx_rules CLI）→ 摘要須等於 case.json 的 expected_sha256；
B. 同一份合成行情寫進本機 M1 格式（data/m1/<品種>/<年>.parquet）→ 本機轉接層 run_rule_yaml → 工作端 → 轉回；
   B 寫出的上游格式 trades.csv／orders.csv／skipped_entries.csv／pyramid_legs.csv 須與 A 逐位元組相同，
   B 回傳的逐筆字串列須與 A 的 trades.csv 逐列相同。
"""
import csv
import io
import json
import subprocess
import textwrap
from pathlib import Path

import pandas as pd
import pytest

from fx.external import fx_next_backend as fnb

pytestmark = pytest.mark.slow

CFG = fnb.backend_settings()
UPSTREAM = CFG["upstream_root"]
CASES = UPSTREAM / "tests" / "golden" / "cases"
COMPARED_CSV = ("trades.csv", "orders.csv", "skipped_entries.csv", "pyramid_legs.csv")
SYNTH = sorted(p.name for p in CASES.glob("synth_*")) if CASES.is_dir() else []

needs_backend = pytest.mark.skipif(not fnb.availability()["ready"], reason="fx-next 第二後端 venv 或上游原始碼不存在")

_UPSTREAM_GOLDEN = textwrap.dedent("""
    import json, sys
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    import engine_golden as G, synth_market
    case_dir, tmp = Path(sys.argv[2]), Path(sys.argv[3])
    (tmp / "fxn_data").mkdir(exist_ok=True)
    inp = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))["inputs"]
    m = inp["market"]
    synth_market.write(tmp / "market", inp["symbol"], m["start"], m["end"], int(m["seed"]))
    rc, log, files = G.run_new(case_dir / "rule.yaml", tmp / "market", inp["symbol"], inp["start"], inp["end"],
                               inp["tier"], tmp / "cli", drop_manifest_hashes=True,
                               extra_args=inp.get("engine_args") or ())
    if rc != 0:
        raise SystemExit(log[-3000:])
    (tmp / "digest.bin").write_bytes(G.digest(files))
""")


def _upstream_cli(case_dir: Path, tmp: Path) -> str:
    import hashlib
    done = subprocess.run([str(CFG["venv_python"]), "-B", "-c", _UPSTREAM_GOLDEN, str(UPSTREAM / "tests" / "golden"),
                           str(case_dir), str(tmp)], cwd=str(tmp), capture_output=True, text=True, timeout=900,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "FX_NEXT_DATA_ROOT": str(tmp / "fxn_data")})
    assert done.returncode == 0, done.stderr[-3000:] + done.stdout[-3000:]
    return hashlib.sha256((tmp / "digest.bin").read_bytes()).hexdigest()


def _to_local_m1(market_root: Path, symbol: str, data_dir: Path) -> int:
    from fx.data import store
    frames = [pd.read_parquet(p) for p in sorted((market_root / "data" / symbol).glob("*.parquet"))]
    df = pd.concat(frames, ignore_index=True).rename(columns={"time_utc": "time"})
    df["source"] = "synthetic"
    store.merge_write(data_dir, symbol, df)
    return len(df)


@needs_backend
@pytest.mark.parametrize("case", SYNTH)
def test_synthetic_golden_through_local_adapter(case, tmp_path):
    case_dir = CASES / case
    meta = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    inp = meta["inputs"]
    # A：上游自己的黃金執行器
    digest = _upstream_cli(case_dir, tmp_path)
    assert digest == meta["expected_sha256"], f"{case}：上游黃金摘要不符（venv 套件版本？）"
    # B：本機 M1 往返 → 轉接層全鏈路
    data_dir = tmp_path / "local_data"
    _to_local_m1(tmp_path / "market", inp["symbol"], data_dir)
    args = list(inp.get("engine_args") or ())
    end_policy = args[args.index("--end-policy") + 1] if "--end-policy" in args else "legacy"
    out = tmp_path / "adapter"
    res = fnb.run_rule_yaml((case_dir / "rule.yaml").read_text(encoding="utf-8"), symbol=inp["symbol"],
                            start=inp["start"], end=inp["end"], tier=inp["tier"], version="all",
                            end_policy=end_policy, data_dir=data_dir, write_dir=out)
    assert res["backend"] == "fx-next-engine"
    cli = tmp_path / "cli"
    compared = 0
    for p in sorted(cli.rglob("*")):
        if p.name not in COMPARED_CSV:
            continue
        rel = p.relative_to(cli)
        mine = out / rel
        assert mine.is_file(), f"轉接層缺 {rel}"
        assert mine.read_bytes() == p.read_bytes(), f"{case}：{rel} 與上游黃金輸出不同"
        compared += 1
    extra = {q.relative_to(out) for q in out.rglob("*.csv")} - {q.relative_to(cli) for q in cli.rglob("*.csv")}
    assert not extra, f"轉接層多出檔案 {extra}"
    # 逐筆字串列（JSON 回傳）＝ 上游 trades.csv 逐列
    n_rows = 0
    for run in res["runs"]:
        rows = []
        for path in cli.glob(f"{run['symbol']}/{run['tier']}/*/trades.csv"):
            data = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"))))
            if data and run["columns"] == data[0]:
                rows.append(data[1:])
        expected = [r for r in rows if [t["row"] for t in run["trades"]] == r]
        assert expected, f"{case} {run['tier']} {run['version']}：逐筆字串列與上游 trades.csv 不同"
        n_rows += len(run["trades"])
    assert n_rows == res["trade_count"]
    print(f"\n[golden] {case}: 上游摘要一致；比對 {compared} 檔逐位元組相同；逐筆 {n_rows} 筆相同")


@needs_backend
def test_real_eurusd_tune_year_smoke_and_validation_segment_refused():
    from fx.data import config
    if not (config.data_dir() / "m1" / "EURUSD" / "2019.parquet").is_file():
        pytest.skip("本機沒有 EURUSD 2019 M1")
    rule = (CASES / "synth_h1_sma_eurusd" / "rule.yaml").read_text(encoding="utf-8")
    res = fnb.run_rule_yaml(rule, symbol="EURUSD", start="2019-01-01", end="2019-12-31", tier="normal")
    assert res["trade_count"] > 0 and all(t["backend"] == "fx-next-engine" for t in res["trades"])
    print(f"\n[smoke] EURUSD 2019 調參段：{res['trade_count']} 筆，耗時 {res['elapsed_s']} 秒")
    with pytest.raises(fnb.SegmentRefused):
        fnb.run_rule_yaml(rule, symbol="EURUSD", start="2021-01-04", end="2021-12-30")
