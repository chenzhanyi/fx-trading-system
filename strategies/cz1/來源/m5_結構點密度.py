"""CZ1：按「50 根內約 4 個結構點」的密度，統計 M5 上的結構點門檻。

用戶 2026-11-11 委託 AI 定 M5 的結構點門檻。方法（協調者定，本腳本照做）：
  - 數據：EURUSD M5（data/derived/M5/EURUSD/），只讀調參段 2015-01-01 至 2021-01-01（左閉右開，按開盤時刻）。
  - 價格：中間價 = (買價 + 賣價) ÷ 2，按 5 位小數四捨五入（恰好一半進位）。
  - 結構點：規則單 D2 的算法（門檻 r 點，1 點 = 0.0001）。
  - 窗口：從第一根起每隔 50 根取一個 50 根的窗口（互不重疊），窗口內單獨跑 D2，數確認的結構點個數。
  - 對門檻 4、5、…、20 點各算窗口結構點個數的中位數；取「中位數最接近 4」的門檻，並列取較大的。
本腳本只數結構點個數，不計算任何交易、信號、盈虧。

用法（項目根目錄）：.venv/bin/python "strategies/cz1/來源/m5_結構點密度.py"
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))
from fx.data import config  # noqa: E402

SYMBOL = "EURUSD"
START, END = pd.Timestamp("2015-01-01", tz="UTC"), pd.Timestamp("2021-01-01", tz="UTC")
WINDOW = 50
TARGET = 4
CANDIDATES = range(4, 21)


def round5(x: np.ndarray, digits: int) -> np.ndarray:
    """十進制四捨五入，恰好一半進位；先規整到 digits+4 位吸收浮點噪聲（與 fx 的 round_to_digits 同口徑）。"""
    s = 10.0 ** digits
    return np.floor(np.round(x * s, 4) + 0.5) / s


def pivots(hi: np.ndarray, lo: np.ndarray, r: float, digits: int) -> int:
    """規則單 D2：回傳確認的結構點個數。r 是價格幅度。"""
    n = len(hi)
    if n < 2:
        return 0
    cnt, state = 0, 0                     # 0 未定 / 1 上行 / -1 下行
    hi_i, hi_p, lo_i, lo_p = 0, hi[0], 0, lo[0]
    for i in range(1, n):
        if hi[i] > hi_p:
            hi_i, hi_p = i, hi[i]
        if lo[i] < lo_p:
            lo_i, lo_p = i, lo[i]
        if state != -1 and hi_i < i and round(hi_p - lo[i], digits) >= r:
            cnt += 1
            state = -1
            hi_i, hi_p, lo_i, lo_p = i, hi[i], i, lo[i]
        elif state != 1 and lo_i < i and round(hi[i] - lo_p, digits) >= r:
            cnt += 1
            state = 1
            hi_i, hi_p, lo_i, lo_p = i, hi[i], i, lo[i]
    return cnt


def main() -> None:
    spec = config.symbol(SYMBOL)
    digits, pip = int(spec["digits"]), float(spec["pip_size"])
    d = config.data_dir() / "derived" / "M5" / SYMBOL
    df = pd.concat([pd.read_parquet(d / f"{y}.parquet") for y in range(2015, 2021)], ignore_index=True)
    t = pd.to_datetime(df["open_time"], utc=True)
    df = df[(t >= START) & (t < END)].sort_values("open_time").drop_duplicates("open_time").reset_index(drop=True)
    hi = round5((df["bid_high"].to_numpy(float) + df["ask_high"].to_numpy(float)) / 2, digits)
    lo = round5((df["bid_low"].to_numpy(float) + df["ask_low"].to_numpy(float)) / 2, digits)
    n_win = len(df) // WINDOW
    print(f"M5 根數 {len(df)}（{df['open_time'].iloc[0]} 至 {df['open_time'].iloc[-1]}），50 根窗口 {n_win} 個")
    print("| 門檻（點） | 窗口數 | 結構點個數中位數 | 平均 | 25% 分位 | 75% 分位 | 中位數與 4 的差 |")
    print("|---|---|---|---|---|---|---|")
    rows = []
    for rp in CANDIDATES:
        r = round(rp * pip, digits)
        c = np.array([pivots(hi[k * WINDOW:(k + 1) * WINDOW], lo[k * WINDOW:(k + 1) * WINDOW], r, digits)
                      for k in range(n_win)])
        med = float(np.median(c))
        rows.append((rp, med))
        print(f"| {rp} | {n_win} | {med:g} | {c.mean():.2f} | {np.percentile(c, 25):g} | "
              f"{np.percentile(c, 75):g} | {abs(med - TARGET):g} |")
    best = min(rows, key=lambda x: (abs(x[1] - TARGET), -x[0]))[0]
    div = int(np.floor(best * 2 / 3 + 0.5))
    print(f"\n選出 entry_rev_pips = {best}；div_rev_pips = round({best} × 2/3) = {div}")


if __name__ == "__main__":
    main()
