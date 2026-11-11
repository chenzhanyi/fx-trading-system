"""python -m fx strategy sample：抽幾筆成交，連同前後 K 線寫成 md，供只拿規則單的人手工核對。

- 與 verify 同一個默認區間（調參段內），跑一次，按固定種子抽 n 筆，盡量覆蓋多空和不同出場原因。
- 每筆：成交記錄（不含盈虧）、入場前「所需數據」各週期的回看 K 線、持倉期間到出場的判定週期 K 線。
- 一律只列出出場時刻之前已收盤的 K 線（close_time ≤ 出場時刻）。
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from .sheet import CODE_NAME, SHEET_NAME, eval_lookback, file_sha256, parse, sheet_sha256
from .verify import VerifyRefused, prepare

SEED = 20261110
SAMPLE_DIR = "抽查"
PX = ["bid_open", "bid_high", "bid_low", "bid_close", "ask_open", "ask_high", "ask_low", "ask_close"]
REASON_TEXT = {"stop": "止損", "both_stop": "同一根 M1 內止損止盈都碰到，按止損", "target": "止盈",
               "signal_close": "策略發出平倉指令", "end_of_data": "數據結束強平"}


def pick(trades: list[dict], n: int, seed: int = SEED) -> list[dict]:
    """按（方向, 出場原因）分組，各組輪流隨機抽，直到 n 筆。"""
    rng = np.random.default_rng(seed)
    groups: dict[tuple, list[dict]] = {}
    for t in trades:
        groups.setdefault((t["direction"], t["exit_reason"]), []).append(t)
    keys = sorted(groups)
    for k in keys:
        rng.shuffle(groups[k])
    out = []
    while len(out) < min(n, len(trades)):
        for k in keys:
            if groups[k] and len(out) < n:
                out.append(groups[k].pop())
    return sorted(out, key=lambda t: t["trade_id"])


def _fmt_t(x) -> str:
    return "—" if x is None else pd.Timestamp(x).strftime("%Y-%m-%d %H:%M")


def _fmt_p(x, digits) -> str:
    return "—" if x is None else f"{float(x):.{digits}f}"


def _fmt_x(x) -> str:
    """成交記錄裡的價格：止損止盈可能不是整數個最小單位，給到 8 位小數、去掉尾零，不四捨五入成報價精度。"""
    return "—" if x is None else (f"{float(x):.8f}".rstrip("0").rstrip("."))


def _bars_table(df: pd.DataFrame, digits: int) -> list[str]:
    hd = ["開盤時刻(UTC)", "收盤時刻(UTC)", "買開", "買高", "買低", "買收", "賣開", "賣高", "賣低", "賣收",
          "中開", "中高", "中低", "中收"]
    out = ["| " + " | ".join(hd) + " |", "|" + "---|" * len(hd)]
    d1 = digits + 1                            # 中間價可能多半個最小單位
    for r in df.itertuples(index=False):
        mids = [(getattr(r, f"bid_{f}") + getattr(r, f"ask_{f}")) / 2 for f in ("open", "high", "low", "close")]
        cells = [_fmt_t(r.open_time), _fmt_t(r.close_time), *(_fmt_p(getattr(r, c), digits) for c in PX),
                 *(_fmt_p(m, d1) for m in mids)]
        out.append("| " + " | ".join(cells) + " |")
    return out


def sample(code_dir: Path, n: int = 5, start=None, end=None, *, m1=None, segments=None, spec=None,
           lint_report=None, out_dir: Path | None = None, seed: int = SEED) -> Path:
    from ..backtest import run_backtest
    from ..backtest.gate import Gate
    from .lint import lint

    code_dir = Path(code_dir)
    rep = lint_report or lint(code_dir)
    if rep.errors:
        raise VerifyRefused(f"lint 有 {len(rep.errors)} 個錯誤，先改掉（python -m fx strategy lint {code_dir.name}）")
    if not rep.has_code:
        raise VerifyRefused("還沒有 strategy.py")
    if n < 1:
        raise VerifyRefused("--n 至少為 1")
    rs = prepare(code_dir, start, end, m1=m1, segments=segments, spec=spec)
    strat = rs.cls()
    res = run_backtest(rs.m1, strat, **rs.kwargs)
    chosen = pick(res.trades, n, seed)
    sh = parse(code_dir / SHEET_NAME)
    params = dict(getattr(strat, "params", None) or {}) or dict(sys.modules[rs.cls.__module__].DEFAULTS)
    digits = int(rs.spec.get("digits", 5))
    gate = Gate(rs.m1)
    m1_t = rs.m1["time"]
    now = datetime.now(timezone.utc)

    L = [f"# 抽查：{sh.title[1] if sh.title else rs.code}（{rs.code} v{rep.version}）", ""]
    L += ["給核對的人：只對照規則單 `規則單.md`，逐筆判斷「符合 / 不符合 / 算不出來（規則單哪一句不夠明確）」。", ""]
    L += ["| 項目 | 內容 |", "|---|---|",
          f"| 生成時間（UTC） | {now:%Y-%m-%d %H:%M:%S} |",
          f"| 品種 / 判定週期 | {rs.symbol} / {rs.timeframe} |",
          f"| 數據區間 | {rs.start.date()} ~ {rs.end.date()}（不含），暖機自 {rs.warm.date()} |",
          f"| 參數 | {'，'.join(f'{k}={v}' for k, v in params.items())} |",
          f"| 抽樣 | 共 {len(res.trades)} 筆成交，按種子 {seed} 抽 {len(chosen)} 筆（按多空 × 出場原因分組輪流抽） |",
          f"| 規則單指紋 | `{sheet_sha256(code_dir / SHEET_NAME)}` |",
          f"| strategy.py 指紋 | `{file_sha256(code_dir / CODE_NAME)}` |", ""]
    L += ["說明：", "",
          "- 時間一律 UTC，K 線以開盤時刻標記；「收盤時刻」是名義收盤（M15 那根 10:00 開、10:15 收）。",
          "- 信號時刻 = 判定週期某根 K 線收盤的時刻；策略在這一刻只看得到收盤時刻不晚於它的 K 線。",
          "- 成交在信號之後第一根 M1 的開盤：做多按賣價入場、買價出場，做空相反。",
          "- 止損止盈由引擎逐根 M1 檢查：做多看買價的高低，做空看賣價的高低；同一根 M1 內都碰到按止損。"
          "出場那根 M1 在出場時刻之後才收盤，所以不在下面的表裡。",
          "- 表裡的價格：買價、賣價是數據原值；中間價 =（買 + 賣）÷ 2，多保留一位小數。",
          "- 這份文件不含盈虧金額。", ""]
    if not chosen:
        L += ["這段區間零成交，沒有可抽查的成交。", ""]
    for k, t in enumerate(chosen, 1):
        L += [f"## 第 {k} 筆（成交編號 {t['trade_id']}，{'做多' if t['direction'] == 'long' else '做空'}）", ""]
        mods = "；".join(f"{_fmt_t(m['time'])} {'止損' if m['field'] == 'stop' else '止盈'} "
                        f"{_fmt_x(m['old'])} → {_fmt_x(m['new'])}（信號 {_fmt_t(m['signal_time'])}）"
                        for m in t["modifications"]) or "無"
        ind = "，".join(f"{a}={b:.{digits + 2}f}" if isinstance(b, float) else f"{a}={b}"
                       for a, b in t["indicators"].items()) or "無"
        L += ["| 欄位 | 值 |", "|---|---|",
              f"| 方向 | {'做多' if t['direction'] == 'long' else '做空'} |",
              f"| 入場信號時刻 | {_fmt_t(t['signal_time'])} |",
              f"| 入場成交 | {_fmt_t(t['entry_time'])} @ {_fmt_x(t['entry_price'])} |",
              f"| 手數 | {t['lots']} |",
              f"| 倉位比例 | {t.get('size_factor', 1.0)} |",
              f"| 初始止損 / 止盈 | {_fmt_x(t['initial_stop'])} / {_fmt_x(t['initial_target'])} |",
              f"| 中途改單 | {mods} |",
              f"| 出場時的止損 / 止盈 | {_fmt_x(t['stop'])} / {_fmt_x(t['target'])} |",
              f"| 出場信號時刻 | {_fmt_t(t['exit_signal_time'])} |",
              f"| 出場成交 | {_fmt_t(t['exit_time'])} @ {_fmt_x(t['exit_price'])} |",
              f"| 出場原因 | {REASON_TEXT.get(t['exit_reason'], t['exit_reason'])}"
              f"{('（' + t['exit_note'] + '）') if t['exit_note'] else ''} |",
              f"| 入場時的指標快照（策略記錄） | {ind} |", ""]
        sig = pd.Timestamp(t["signal_time"])
        exit_t = pd.Timestamp(t["exit_time"])
        gate._set_now(sig)
        for d in sh.data_rows:
            try:
                nb = eval_lookback(d.lookback, params)
            except ValueError:
                continue
            bars = gate.bars(d.tf, nb)
            L += [f"### 入場信號時刻 {_fmt_t(sig)} 看得到的 {d.tf}（最後 {len(bars)} 根，所需數據：{d.lookback}；{d.purpose}）",
                  ""] + _bars_table(bars, digits) + [""]
        # 持倉期間：判定週期上，信號那根之後、出場時刻之前已收盤的 K 線
        cutoff = exit_t
        n_m1 = int((m1_t + pd.Timedelta(minutes=1) <= cutoff).sum())
        g2 = Gate(rs.m1.iloc[:n_m1])
        g2._set_now(cutoff)
        tf_all = g2.bars(rs.timeframe, 10**7)
        hold = tf_all[(tf_all["close_time"] > sig) & (tf_all["close_time"] <= cutoff)]
        L += [f"### 持倉期間的 {rs.timeframe}（信號之後到出場時刻 {_fmt_t(cutoff)} 之前已收盤的 {len(hold)} 根）", ""]
        L += (_bars_table(hold, digits) if len(hold) else ["（入場到出場之間沒有收盤的判定週期 K 線）"]) + [""]
        L += ["### 核對結論（由核對的人填）", "", "- 入場條件：", "- 過濾條件：", "- 止損價：", "- 出場：",
              "- 結論：符合 / 不符合 / 算不出來", ""]
    out_dir = Path(out_dir) if out_dir else code_dir / SAMPLE_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"抽查-v{rep.version}-{now:%Y%m%d-%H%M%S}.md"
    path.write_text("\n".join(L), encoding="utf-8")
    return path
