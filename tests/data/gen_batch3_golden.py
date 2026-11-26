"""Regenerate the batch3 golden from c95afb4 in an isolated temporary package.

Run from the repository root with the project Python on PATH:
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python tests/data/gen_batch3_golden.py
"""
from __future__ import annotations

import json
import importlib
import sys
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
BASELINE = "c95afb40ef8dc19923df60fc97ba3def2e07f0d1"
SPEC = {"pip_size": 0.0001, "contract_size": 100000, "min_lot": 0.01, "lot_step": 0.01,
        "quote_currency": "USD"}
SEGMENTS = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
            "holdout": ["2100-01-01", None]}
START = "2024-07-10 10:00"


def m1(over=None, n=20, spread=0.0002):
    over = over or {}
    rows = []
    rng = np.random.default_rng(20261126)
    for i, t in enumerate(pd.date_range(START, periods=n, freq="1min", tz="UTC")):
        center = 1.1 + float(rng.uniform(-0.0000001, 0.0000001))
        o, h, lo, c = over.get(i, (center,) * 4)
        rows.append({"time": t, "bid_open": o, "bid_high": h, "bid_low": lo, "bid_close": c,
                     "ask_open": o + spread, "ask_high": h + spread, "ask_low": lo + spread,
                     "ask_close": c + spread, "volume": float(rng.integers(1, 10)), "source": "synthetic"})
    return pd.DataFrame(rows)


class Script:
    def __init__(self, plan):
        self.plan = {pd.Timestamp(k): v for k, v in plan.items()}

    def on_bar(self, ctx):
        return self.plan.get(ctx.now)


def t(s):
    return pd.Timestamp(f"2024-07-10 {s}", tz="UTC")


def scenarios(bt):
    Open, Close, PlaceOrder = bt.Open, bt.Close, bt.PlaceOrder

    def run(data, plan):
        return bt.run_backtest(data, Script(plan), symbol="EURUSD", spec=SPEC, timeframe="M5",
                               segments=SEGMENTS, sizing=bt.Sizing("fixed", lots=0.1))

    return {
        "target": run(m1({8: (1.1, 1.1010, 1.1, 1.1)}),
                      {t("10:05"): Open("long", stop=1.095, target=1.101)}),
        "stop": run(m1({8: (1.1, 1.1, 1.0989, 1.1)}), {t("10:05"): Open("long", stop=1.099)}),
        "both_stop": run(m1({8: (1.1, 1.1015, 1.0985, 1.1)}),
                         {t("10:05"): Open("long", stop=1.099, target=1.101)}),
        "limit_intrabar": run(m1({7: (1.1, 1.1003, 1.0995, 1.1)}),
                              {t("10:05"): PlaceOrder("limit", "long", 1.0999, stop=1.095)}),
        "limit_open": run(m1({5: (1.0997, 1.1, 1.0996, 1.1)}),
                          {t("10:05"): PlaceOrder("limit", "long", 1.0999, stop=1.095)}),
        "limit_open_stop": run(m1({5: (1.094, 1.095, 1.093, 1.094)}),
                               {t("10:05"): PlaceOrder("limit", "long", 1.0999, stop=1.095)}),
        "stop_order": run(m1({7: (1.1000, 1.1011, 1.1000, 1.1005)}),
                          {t("10:05"): PlaceOrder("stop", "long", 1.101, stop=1.095)}),
        "partial_eod": run(m1(), {t("10:05"): Open("long", stop=1.095),
                                  t("10:10"): Close(fraction=0.4)}),
        "rejected_order": run(m1({5: (1.103, 1.1035, 1.1025, 1.103)}),
                              {t("10:05"): PlaceOrder("stop", "long", 1.101,
                                                       stop=1.095, target=1.102)}),
        "short_target": run(m1({7: (1.1, 1.1, 1.0988, 1.1)}),
                             {t("10:05"): Open("short", stop=1.105, target=1.099)}),
        "short_limit": run(m1({7: (1.1, 1.1003, 1.0998, 1.1)}),
                            {t("10:05"): PlaceOrder("limit", "short", 1.1001, stop=1.105)}),
    }


def copy_baseline(tmp: Path):
    """Load c95afb4 sources under baseline_fx, never touching current fx modules."""
    root = tmp / "baseline_fx"
    (root / "backtest").mkdir(parents=True)
    (root / "data").mkdir()
    # Namespace package avoids fx/__init__.py and any config discovery.
    rels = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", BASELINE, "src/fx/backtest"],
                                   cwd=ROOT, text=True).splitlines()
    for rel in rels:
        target = root / Path(rel).relative_to("src/fx")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(subprocess.check_output(["git", "show", f"{BASELINE}:{rel}"], cwd=ROOT))
    for rel in ("src/fx/data/resample.py", "src/fx/data/store.py"):
        target = root / Path(rel).relative_to("src/fx")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(subprocess.check_output(["git", "show", f"{BASELINE}:{rel}"], cwd=ROOT))
    return root


def main():
    # Exercise the production serializer itself; the baseline Result is duck-typed and
    # the serializer's ledger helper is unchanged from the pinned baseline.
    from fx.stratgen.verify import _jsonable_trades
    with tempfile.TemporaryDirectory(prefix="batch3-golden-", dir="/tmp") as td:
        root = copy_baseline(Path(td))
        sys.path.insert(0, str(root.parent))
        bt = importlib.import_module("baseline_fx.backtest")
        baseline_ledger = importlib.import_module("baseline_fx.backtest.ledger")
        result = {}
        for name, res in scenarios(bt).items():
            content = _jsonable_trades(res)
            params = json.dumps(baseline_ledger._jsonable(res.params), ensure_ascii=False, indent=1)
            result[name] = {"content": content, "params": params}
        out = Path(__file__).with_name("batch3_golden.json")
        out.write_text(json.dumps({"source_commit": BASELINE, "scenarios": result}, ensure_ascii=False,
                                  indent=2) + "\n", encoding="utf-8")
        print(f"wrote {out}")


if __name__ == "__main__":
    main()
