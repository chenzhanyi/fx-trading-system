"""篩選測試的共用件：合成 M1（按小時給漂移，故意造出可被利用的日內規律）和「故意有優勢」的測試策略。

測試策略只存在於臨時目錄，不放進 strategies/。它在 entry_hour 點整開多、持有一小時後平倉；
合成數據在指定的小時裡有確定的漂移，所以優勢大小、參數鄰域、驗證段好壞都可以由數據直接控制。
凍結.json 由這裡按當前文件指紋直接寫出（篩選只認凍結狀態；完整的 lint/verify/freeze 另有測試）。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from fx.data import store
from fx.stratgen.sheet import file_sha256, sheet_sha256

SEGS = {"tune": ["2024-01-01", "2024-03-01"], "validate": ["2024-03-01", "2024-04-01"],
        "holdout": ["2024-04-01", None]}

CFG = {"lots": 1.0, "min_trades_tune": 30,
       "cost_stress": [{"name": "滑點 0.5", "mode": "data", "slippage_pips": 0.5},
                       {"name": "滑點 1.0", "mode": "data", "slippage_pips": 1.0},
                       {"name": "統一較差點差", "mode": "fixed", "slippage_pips": 0.0}],
       "fixed_spread_pips": {"EURUSD": 1.6, "XAUUSD": 53.0},
       "neighbor_float_frac": 0.1, "neighbor_min_positive_ratio": 0.7, "max_correlation": 0.7,
       "workers": 1}

SHEET = """# 測試優勢策略

## 基本信息

| 項目 | 內容 |
|---|---|
| 名稱 | 測試優勢策略 {code} |
| 代號 | {code} |
| 版本 | 1 |
| 品種 | EURUSD |
| 判定週期 | H1 |
| 類型 | 日內 |
| 狀態 | 已凍結 |

## 入場

- **E1**〔用戶裁定〕`entry_hour` 點整開多。

## 參數表

| 名稱 | 預設值 | 允許範圍 | 含義 | 出處 |
|---|---|---|---|---|
| entry_hour | 8 | 1–22 | 開倉的整點（UTC） | 〔用戶裁定〕 |
| stop_pips | 20.0 | 5.0–50.0 | 止損距離（點） | 〔用戶裁定〕 |
| hold | 1 | 固定 | 持有幾小時 | 〔用戶裁定〕 |
{extra}
## 凍結記錄

- v1 凍結。
"""

CODE = '''from fx.backtest.strategy import Close, Open

DEFAULTS = {"entry_hour": 8, "stop_pips": 20.0, "hold": 1}


class Strategy:
    title = "測試優勢策略"

    def __init__(self, **params):
        p = {**DEFAULTS, **params}
        if set(p) != set(DEFAULTS):
            raise ValueError("未知參數")
        self.params = p

    def on_bar(self, ctx):
        b = ctx.bars("H1", 1)
        if len(b) < 1:
            return None
        h = b["open_time"].iloc[-1].hour
        e = self.params["entry_hour"]
        if ctx.position is None and h == (e - 1) % 24:
            c = float((b["bid_close"].iloc[-1] + b["ask_close"].iloc[-1]) / 2)
            return Open("long", stop=c - self.params["stop_pips"] * 0.0001)
        if ctx.position is not None and h == (e + self.params["hold"] - 1) % 24:
            return Close("到時")
        return None
'''


def make_strategy(root: Path, code: str = "edge_a", *, frozen: bool = True, extra: str = "") -> Path:
    d = Path(root) / code
    d.mkdir(parents=True)
    (d / "規則單.md").write_text(SHEET.format(code=code, extra=extra), encoding="utf-8")
    (d / "strategy.py").write_text(CODE, encoding="utf-8")
    if frozen:
        freeze_now(d)
    return d


def freeze_now(d: Path) -> None:
    cur = {"version": 1, "date": "2026-11-11", "sheet_sha256": sheet_sha256(d / "規則單.md"),
           "code_sha256": file_sha256(d / "strategy.py")}
    (d / "凍結.json").write_text(json.dumps({"code": d.name, "current": cur, "history": [cur]}), encoding="utf-8")


def make_data(data_dir: Path, profile: dict, *, val_sign: float = 1.0, seed: int = 0,
              start="2023-12-01", end="2024-05-01", spread_pips=0.3) -> pd.DataFrame:
    """weekday M1；profile = {UTC 小時: 這一小時的漂移（點）}。驗證段起（2024-03-01）漂移乘 val_sign。"""
    t = pd.date_range(start, end, freq="1min", tz="UTC", inclusive="left")
    t = t[t.day_of_week < 5]
    rng = np.random.default_rng(seed)
    per_min = np.array([profile.get(h, 0.0) / 60 for h in range(24)])[t.hour] * 0.0001
    per_min = np.where(t >= pd.Timestamp("2024-03-01", tz="UTC"), per_min * val_sign, per_min)
    mid = 1.1 + np.cumsum(per_min + rng.normal(0, 0.00001, len(t)))
    half = spread_pips * 0.0001 / 2
    df = pd.DataFrame({"time": t})
    for side, s in (("bid", -half), ("ask", half)):
        df[f"{side}_open"] = mid + s
        df[f"{side}_high"] = mid + s + 0.00002
        df[f"{side}_low"] = mid + s - 0.00002
        df[f"{side}_close"] = mid + s
    df["volume"] = 1.0
    df["source"] = "archive"
    df = store.normalize(df)
    out = store.m1_dir(data_dir, "EURUSD")
    out.mkdir(parents=True, exist_ok=True)
    for y, g in df.groupby(df["time"].dt.year):
        g.reset_index(drop=True).to_parquet(out / f"{y}.parquet")
    return df


EDGE = {7: 10.0, 8: 10.0, 9: 10.0}            # 7–10 點持續上漲：基準和鄰居都賺
FRAGILE = {7: -15.0, 8: 10.0, 9: -15.0}       # 只有 8 點賺，挪一小時就大虧
THIN = {7: 1.0, 8: 1.0, 9: 1.0}               # 優勢只有 1 點：加滑點就沒了
FLAT = {}                                     # 沒有優勢


def edit_file(p: Path, old: str, new: str) -> None:
    s = Path(p).read_text(encoding="utf-8")
    assert old in s, f"{p} 裡找不到 {old!r}"
    Path(p).write_text(s.replace(old, new, 1), encoding="utf-8")


def mark_tuned(d: Path, version: int = 1, *, failed=False, legacy=False, fixed=False) -> Path:
    """Create a committed screening-basis plan and its scored grid in the fixture's own repo.

    ``fixed``：登記為空核心（無可調數值參數），網格只有凍結預設值的基準一組。
    """
    import subprocess
    from fx.screen.v2_rules import canonical_hash
    from fx.tuning.plateau import select_registered

    d = Path(d)
    root = d.parent.parent
    if not (root / ".git").is_dir():
        subprocess.run(["git", "init", "-q", str(root)], check=True)
    git = ["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=fixture@example.invalid",
           "-c", "commit.gpgSign=false"]
    freeze_path = d / "凍結.json"
    current = json.loads(freeze_path.read_bytes())["current"]
    hashes = {} if legacy else {k: current[k] for k in ("sheet_sha256", "code_sha256")}
    axes = {} if fixed else {"entry_hour": [7, 8, 9]}
    manifest_id = f"{d.name}-v{version}"
    entry = {"code": d.name, "version": version, "core": axes, **hashes}
    manifest = {"schema": "tune_batch_manifest_v1", "manifest_id": manifest_id, "strategies": [entry]}
    digest = canonical_hash(manifest)
    manifest["manifest_sha256"] = digest
    rel = Path("docs") / "fixture-plans" / (manifest_id + ".json")
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(json.dumps(manifest), encoding="utf-8")
    paths = [str(rel), str(freeze_path.relative_to(root))]
    subprocess.run([*git, "add", "--", *paths], check=True)
    if subprocess.run([*git, "diff", "--cached", "--quiet", "--", *paths]).returncode:
        subprocess.run([*git, "commit", "-qm", "Fixture plan and freeze", "--", *paths], check=True)

    default = {} if fixed else {"entry_hour": 8}
    cases = [{"status": "done", "params": {"entry_hour": v}, "baseline": v == 8,
              "expectancy_pips": -1 if failed else 1,
              "n_trades": 24} for v in (axes or {"entry_hour": [8]})["entry_hour"]]
    stage = {"phase": "first_batch_fail" if failed else "screen",
             "preflight": {"defaults": default, "core": axes, **hashes},
             "grid": {"batch_id": "012345abcdef", "state": "done", "values": axes, "cases": cases,
                      "client_ref": f"tb-{digest[:12]}-{d.name}-grid"},
             "plateau": select_registered(axes, cases, default=default)}
    if not failed:
        stage.update(to_version=version, retune={"skipped": True}, screen={"version": version, "state": "new", **hashes})
    path = root / ".cache" / "tune-batch" / digest[:12] / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"manifest_id": manifest_id, "manifest_sha256": digest,
                                "manifest_path": rel.as_posix(), "strategies": {d.name: stage}}), encoding="utf-8")
    return path
