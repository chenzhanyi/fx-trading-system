"""python -m fx strategy sample：抽幾筆成交，連同前後 K 線寫成 md，供只拿規則單的人手工核對。

- 與 verify 同一個默認區間（調參段內），跑一次，按固定種子抽樣：先保證「方向 × 出場原因」每種組合至少一筆，
  再輪流補到 n 筆；另外固定加抽「取整後兩線相等或只差一個最小單位」的邊界成交（有的話，最多 BOUNDARY_MAX 筆）。
- 每筆：成交記錄（不含盈虧）、入場時是否空倉與上一筆的出場、入場和出場信號時的指標快照（策略提供多少給多少）、
  入場前「所需數據」各週期的回看 K 線、持倉期間的判定週期 K 線、入場成交那根 M1、
  觸及型出場（止損、止盈、數據結束）：從觸發所在判定 K 線的第一根 M1 列到觸發那根。
- 判定週期 K 線只列出場時刻之前已收盤的；M1 只列到成交發生的那一根為止，不構成偷看。
- 用了新能力的成交：掛單入場另列從掛單生效到觸發那根的 M1；分批平倉另列每次部分平倉的信號快照和成交那根 M1。
"""
from __future__ import annotations

import sys
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from ..data.resample import resample
from .evidence import applied_trade_through, build_platform_sizing_context, build_rounding_contract, write_ohlc_evidence
from .freeze import read_verify, same_range
from .sheet import CODE_NAME, SHEET_NAME, eval_lookback, file_sha256, parse, sheet_sha256
from .sizing import receipt_sizing_issue, sizing_description, sizing_record
from .verify import VerifyRefused, prepare

SEED = 20261110
SAMPLE_DIR = "抽查"
BOUNDARY_MAX = 2
M1_MAX_ROWS = 120         # 觸發所在判定 K 線內的 M1 超過這麼多根（H4/D1）就只列極值所在根和最後 M1_TAIL 根
M1_TAIL = 30
RESAMPLE_TAIL = 3000      # 找觸發所在判定 K 線開盤時只需最近這麼多根 M1（D1 一根最多 1440 根）
PX = ["bid_open", "bid_high", "bid_low", "bid_close", "ask_open", "ask_high", "ask_low", "ask_close"]
REASON_TEXT = {"stop": "止損", "both_stop": "同一根 M1 內止損止盈都碰到，按止損", "target": "止盈",
               "signal_close": "策略發出平倉指令", "end_of_data": "數據結束強平",
               "balance_depleted": "模擬餘額耗盡，結清餘倉"}
ORDER_TEXT = {"stop": "突破單（stop）", "limit": "回撤單（limit）"}
TOUCH_REASONS = {"stop", "both_stop", "target", "end_of_data"}
FINGERPRINT_TEXT = (
    "規則單指紋的算法：把 `規則單.md` 按 UTF-8 讀出，換行統一成 LF；基本信息表裡「狀態」那一行整行換成 `| 狀態 | |`；"
    "保留「## 凍結記錄」這一行標題，刪掉它下面直到下一個「## 」標題或文末的全部內容；去掉文末的空行，最後補一個換行；"
    "對得到的文字（UTF-8 字節）算 sha256。「狀態」和「凍結記錄」由 freeze 命令寫入，所以不計入。"
    "strategy.py 指紋是文件原始字節的 sha256。也可以用 `python -m fx strategy lint <代號> --json` 看 sheet_sha256。")


def combo(t: dict) -> tuple:
    """分組鍵：（方向, 出場原因）；用了分批平倉或掛單入場的另成一組，保證抽得到。"""
    k = (t["direction"], t["exit_reason"])
    extra = (("分批平倉",) if t.get("partial_exits") else ()) + \
            ((ORDER_TEXT.get(t["entry_order"]["kind"], "掛單") + "入場",) if t.get("entry_order") else ())
    return k + extra


def pick(trades: list[dict], n: int, seed: int = SEED) -> list[dict]:
    """按 combo（方向, 出場原因[, 新能力]）分組，各組輪流隨機抽，直到 n 筆；n 小於組數時先每組一筆。"""
    rng = np.random.default_rng(seed)
    groups: dict[tuple, list[dict]] = {}
    for t in trades:
        groups.setdefault(combo(t), []).append(t)
    keys = sorted(groups)
    for k in keys:
        rng.shuffle(groups[k])
    n = max(n, len(keys))
    out = []
    while len(out) < min(n, len(trades)):
        for k in keys:
            if groups[k] and len(out) < n:
                out.append(groups[k].pop())
    return sorted(out, key=lambda t: t["trade_id"])


def is_boundary(snap: dict, tick: float) -> bool:
    """快照裡取整後的值（鍵名以 _r 結尾）同一根上兩兩相等或只差一個最小單位 ⟹ 邊界。

    依賴策略的快照約定：取整後的值鍵名以 `_r` 結尾，前一根的鍵名含 `_prev`。
    """
    groups: dict[bool, list[float]] = {}
    for k, v in (snap or {}).items():
        if k.endswith("_r") and isinstance(v, (int, float)):
            groups.setdefault("_prev" in k, []).append(float(v))
    for vals in groups.values():
        for i in range(len(vals)):
            for j in range(i + 1, len(vals)):
                if abs(vals[i] - vals[j]) <= tick * (1 + 1e-6):
                    return True
    return False


def pick_boundary(trades: list[dict], chosen: list[dict], tick: float, k: int = BOUNDARY_MAX) -> list[dict]:
    ids = {t["trade_id"] for t in chosen}
    out = [t for t in trades if t["trade_id"] not in ids
           and (is_boundary(t["indicators"], tick) or is_boundary(t.get("exit_indicators"), tick))]
    return out[:k]


def _expiry_text(eo: dict) -> str:
    out = []
    if eo.get("expire_at") is not None:
        out.append(f"到 {_fmt_t(eo['expire_at'])}")
    if eo.get("expire_bars") is not None:
        out.append(f"{eo['expire_bars']} 次判定")
    return "、".join(out) or "不限"


def _fmt_t(x) -> str:
    return "—" if x is None else pd.Timestamp(x).strftime("%Y-%m-%d %H:%M")


def _fmt_p(x, digits) -> str:
    return "—" if x is None else f"{float(x):.{digits}f}"


def _fmt_x(x) -> str:
    """成交記錄裡的價格：止損止盈可能不是整數個最小單位，給到 8 位小數、去掉尾零，不四捨五入成報價精度。"""
    return "—" if x is None else (f"{float(x):.8f}".rstrip("0").rstrip("."))


def _fmt_v(v) -> str:
    if isinstance(v, float):
        return repr(v)
    return str(v)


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


def _m1_table(df: pd.DataFrame, digits: int, mark=None) -> list[str]:
    hd = ["M1 開盤時刻(UTC)", "買開", "買高", "買低", "買收", "賣開", "賣高", "賣低", "賣收", "備註"]
    out = ["| " + " | ".join(hd) + " |", "|" + "---|" * len(hd)]
    for r in df.itertuples(index=False):
        note = (mark or {}).get(pd.Timestamp(r.time), "")
        out.append("| " + " | ".join([_fmt_t(r.time), *(_fmt_p(getattr(r, c), digits) for c in PX), note]) + " |")
    return out


def _snap_table(snap: dict, labels: dict) -> list[str]:
    if not snap:
        return ["（策略沒有提供快照）"]
    out = ["| 鍵 | 含義 | 值 |", "|---|---|---|"]
    for k, v in snap.items():
        out.append(f"| {k} | {labels.get(k, '')} | {_fmt_v(v)} |")
    return out


def _checklist(sheet) -> list[str]:
    out = ["### 核對結論（由核對的人填）", ""]
    for r in sheet.active_rules:
        out.append(f"- {r.id}（{r.section}）：")
    out += ["- 結論：符合 / 不符合 / 算不出來（寫明是規則單哪一句不夠明確）", ""]
    return out


def _platform_sizing_lines(context: dict) -> list[str]:
    spec = context["instrument_spec"]
    sizing = context["sizing"]
    cost = context["cost_model"]
    out = ["## 平台倉位計算上下文", "",
           "此區只提供核算風險手數所需的平台資金狀態，不附收益率、勝率或盈虧統計；不得依這些狀態修改策略規則。base_lots 由平台公式與入場前餘額重算，未從實際手數反推。", "",
           "完整餘額時間線及截止前全部實際成交的入場餘額索引在 JSON manifest。核算未抽樣候選時，按其 M1 fill 開盤時刻查找嚴格早於該時刻的最後餘額事件；同一根 M1 內止損／止盈結算不能用於該根開盤 sizing。", "",
           "| 平台輸入 | 值 |", "|---|---|",
           f"| 初始餘額 | {context['initial_balance']} |",
           f"| 手數模式 | {sizing['mode']} |",
           f"| 固定手數 / 風險比例 | {sizing['lots']} / {sizing['risk_pct']}% |",
           f"| 成本模型 / 點差 / 滑點 | {cost['mode']} / {cost['spread_pips']} / {cost['slippage_pips']} 點 |",
           f"| 品種規格：計價幣 / 每點大小 / 合約大小 | {spec.get('quote_currency')} / {spec.get('pip_size')} / {spec.get('contract_size')} |",
           f"| 最小手 / 手數步長 | {spec.get('min_lot')} / {spec.get('lot_step')} |", "",
           "| 成交編號 | 入場前平台餘額 | 手數計算入場價 | 初始止損 | 獨立重算 base_lots | 規則單比例 |",
           "|---:|---:|---:|---:|---:|---:|"]
    for row in context["sampled_entries"]:
        out.append(f"| {row['trade_id']} | {_fmt_v(row['balance_before_entry'])} | {_fmt_x(row['sizing_entry_price'])} | "
                   f"{_fmt_x(row['initial_stop'])} | {_fmt_v(row['base_lots'])} | {_fmt_v(row['size_factor'])} |")
    out.append("")
    return out


def sample(code_dir: Path, n: int = 5, start=None, end=None, *, m1=None, segments=None, spec=None,
           lint_report=None, out_dir: Path | None = None, seed: int = SEED) -> Path:
    from ..backtest import run_backtest
    from ..backtest.gate import Gate, m1_as_bars
    from .lint import lint

    code_dir = Path(code_dir)
    rep = lint_report or lint(code_dir)
    if rep.errors:
        raise VerifyRefused(f"lint 有 {len(rep.errors)} 個錯誤，先改掉（python -m fx strategy lint {code_dir.name}）")
    if not rep.has_code:
        raise VerifyRefused("還沒有 strategy.py")
    if n < 1:
        raise VerifyRefused("--n 至少為 1")
    rs = prepare(code_dir, start, end, m1=m1, segments=segments, spec=spec, replay_frozen=True)
    verified = read_verify(code_dir)
    if (verified and verified.get("passed") and verified.get("sheet_sha256") == rep.sheet_sha256
            and verified.get("code_sha256") == rep.code_sha256
            and same_range(verified.get("data_range"), {"start": rs.start.isoformat(), "end": rs.end.isoformat()})):
        if issue := receipt_sizing_issue(rs.sizing_requirement, verified, expected=sizing_record(rs.kwargs["sizing"])):
            raise VerifyRefused(issue)
    strat = rs.cls()
    res = run_backtest(rs.m1, strat, **rs.kwargs)
    trades = res.trades
    spec_digits = rs.spec.get("digits")
    digits = 5 if spec_digits is None else int(spec_digits)
    tick = 10.0 ** -digits
    cost = rs.kwargs["cost"]
    through = applied_trade_through(rs.spec, cost.trade_through_pips)
    digits_label = ("未設定（表格顯示默認 5 位）" if cost.trade_through_pips and spec_digits is None
                    else f"{digits} 位")
    chosen = pick(trades, n, seed)
    boundary = pick_boundary(trades, chosen, tick)
    bset = {t["trade_id"] for t in boundary}
    allp = sorted(chosen + boundary, key=lambda t: t["trade_id"])
    combos = sorted({combo(t) for t in trades})
    covered = sorted({combo(t) for t in allp})
    sh = parse(code_dir / SHEET_NAME)
    params = dict(getattr(strat, "params", None) or {}) or dict(sys.modules[rs.cls.__module__].DEFAULTS)
    labels = dict(getattr(rs.cls, "indicator_labels", {}) or {})
    by_id = {t["trade_id"]: t for t in trades}
    gate = Gate(rs.m1)
    m1 = rs.m1.reset_index(drop=True)
    m1_t = m1["time"]
    now = datetime.now(timezone.utc)
    sizing = rs.kwargs["sizing"]
    active_sizing = sizing_record(sizing)

    def combo_text(c):
        return f"{'做多' if c[0] == 'long' else '做空'}×{REASON_TEXT.get(c[1], c[1])}" + "".join(f"×{x}" for x in c[2:])

    L = [f"# 抽查：{sh.title[1] if sh.title else rs.code}（{rs.code} v{rep.version}）", ""]
    if rs.warmup_warning:
        L += [rs.warmup_warning, ""]
    L += ["給核對的人：只對照規則單 `規則單.md`（和規則單模板裡的「引擎統一行為」），逐筆逐條判斷"
          "「符合 / 不符合 / 算不出來（規則單哪一句不夠明確）」。", ""]
    L += ["| 項目 | 內容 |", "|---|---|",
          f"| 生成時間（UTC） | {now:%Y-%m-%d %H:%M:%S} |",
          f"| 校驗基礎倉位 | {sizing_description(active_sizing)}（{rs.sizing_source}） |",
          f"| 品種 / 判定週期 / 報價小數位 | {rs.symbol} / {rs.timeframe} / {digits_label}（最小單位 {tick:.{digits}f}） |",
          f"| 數據區間 | {rs.start.date()} ~ {rs.end.date()}（不含），暖機自 {rs.warm.date()} |",
          f"| 參數 | {'，'.join(f'{k}={v}' for k, v in params.items())} |",
          f"| 抽樣 | 全區間成交 {len(trades)} 筆；本次抽查 {len(allp)} 筆（按種子 {seed} 抽 {len(chosen)} 筆，"
          f"先保證每種「方向×出場原因」至少一筆；另加邊界成交 {len(boundary)} 筆） |",
          f"| 組合覆蓋 | 區間內有 {len(combos)} 種：{'、'.join(combo_text(c) for c in combos) or '無'}；"
          f"本文件覆蓋 {len(covered)} 種 |",
          f"| 規則單指紋 | `{sheet_sha256(code_dir / SHEET_NAME)}` |",
          f"| strategy.py 指紋 | `{file_sha256(code_dir / CODE_NAME)}` |"]
    if cost.commission_usd_per_lot:
        L += [f"| 往返佣金 | {cost.commission_usd_per_lot} USD / 手 |"]
    L += [f"| 穿價點數 | {through['trade_through_pips']} 點（pip） |"]
    if res.orders:
        st: dict = {}
        for o in res.orders:
            st[o["status"]] = st.get(o["status"], 0) + 1
        ST = {"filled": "成交", "cancelled": "策略撤單", "replaced": "被新指令替換", "expired": "過期",
              "rejected": "觸發但被拒", "end_of_data": "數據結束時仍掛著"}
        L += [f"| 掛單 | 共 {len(res.orders)} 張：" + "、".join(f"{ST.get(k, k)} {v}" for k, v in sorted(st.items())) + " |"]
    L += [""]
    if through["comparison"] == "trade_through":
        offset = through["offset_price"]
        comparisons = (
            "止盈多單 bid_high >= 上界(target)，止盈空單 ask_low <= 下界(target)；"
            "多單 limit 入場 ask_open / ask_low <= 下界(limit_price)，"
            "空單 limit 入場 bid_open / bid_high >= 上界(limit_price)。"
        )
        eps = through["epsilon_price"]
        precision = f"epsilon = pip_size × 1e-6 = {eps!r} 價格單位"
        boundaries = "上界(level) = level + offset − epsilon；下界(level) = level − offset + epsilon。"
        L += ["穿價說明：報告提到的「觸發／觸及」須按此 offset 門檻重新核算。",
              f"{precision}；offset = pip_size × 穿價點數 = {offset!r} 價格單位；"
              f"{boundaries}{comparisons}", ""]
    else:
        L += ["止盈與 limit 掛單採觸價比較，價格偏移 offset = 0，價格容差 epsilon = 0。",
              "多單止盈 bid_high >= target，空單止盈 ask_low <= target。"
              "多單 limit 入場看 ask_open / ask_low <= limit_price，空單看 bid_open / bid_high >= limit_price。", ""]
    L += ["說明：", "",
          f"- {FINGERPRINT_TEXT}",
          "- 時間一律 UTC，K 線以開盤時刻標記；「收盤時刻」是名義收盤（M15 那根 10:00 開、10:15 收）。",
          "- 信號時刻 = 判定週期某根 K 線收盤的時刻；策略在這一刻只看得到收盤時刻不晚於它的 K 線。",
          "- 成交在信號之後第一根 M1 的開盤：做多按賣價入場、買價出場，做空相反。",
          "- 止損止盈由引擎逐根 M1 檢查：多單看買價、空單看賣價；同一根 M1 內都碰到按止損。"
          "觸及型出場列出了從觸發所在那根判定 K 線開盤到觸發那根的全部 M1，出場時刻就是觸發那根 M1 的開盤時刻。",
          "- 判定週期的表只列出場時刻之前已收盤的 K 線；M1 表只列到成交發生的那一根。",
          "- 表裡的價格：買價、賣價是數據原值；中間價 =（買 + 賣）÷ 2，多保留一位小數。",
          "- 止損、止盈、出場價按策略或引擎給出的原值顯示（未取整，最多 8 位小數）。",
          "- 指標快照由策略記錄：鍵名以 `_r` 結尾的是取整後的值，含 `_prev` 的是前一根；浮點原值照原樣給出。",
          "- 「邊界成交」= 入場或出場時取整後的兩條線相等或只差一個最小單位，最容易算錯，固定加抽。",
          "- 這份文件不含盈虧金額。逐筆列出的策略快照是策略自行回報的資料，不作獨立計算依據。", ""]
    if not allp:
        L += ["這段區間零成交，沒有可抽查的成交。", ""]
    for k, t in enumerate(allp, 1):
        tag = "，邊界成交" if t["trade_id"] in bset else ""
        L += [f"## 第 {k} 筆（成交編號 {t['trade_id']}，{'做多' if t['direction'] == 'long' else '做空'}{tag}）", ""]
        prev = by_id.get(t["trade_id"] - 1)
        sig = pd.Timestamp(t["signal_time"])
        exit_t = pd.Timestamp(t["exit_time"])
        if prev is None:
            flat = "是（這是區間內第一筆）"
        else:
            flat = ("是" if pd.Timestamp(prev["exit_time"]) <= sig else "否") + \
                   f"（上一筆 #{prev['trade_id']} 於 {_fmt_t(prev['exit_time'])} 出場，原因：" \
                   f"{REASON_TEXT.get(prev['exit_reason'], prev['exit_reason'])}）"
        mods = "；".join(f"{_fmt_t(m['time'])} {'止損' if m['field'] == 'stop' else '止盈'} "
                        f"{_fmt_x(m['old'])} → {'取消' if m['new'] is None else _fmt_x(m['new'])}"
                        f"（信號 {_fmt_t(m['signal_time'])}）"
                        for m in t["modifications"]) or "無"
        eo = t.get("entry_order")
        parts = t.get("partial_exits") or []
        L += ["| 欄位 | 值 |", "|---|---|",
              f"| 方向 | {'做多' if t['direction'] == 'long' else '做空'} |",
              f"| 入場信號時刻 | {_fmt_t(t['signal_time'])} |",
              f"| 入場信號時是否空倉 | {flat} |",
              *([f"| 入場方式 | 掛單：{'做多' if t['direction'] == 'long' else '做空'}{ORDER_TEXT.get(eo['kind'], eo['kind'])}，"
                 f"掛單價 {_fmt_x(eo['price'])}，信號 {_fmt_t(eo['signal_time'])}，生效 {_fmt_t(eo['placed_time'])}，"
                 f"有效期 {_expiry_text(eo)}；"
                 f"{'觸發那根 M1 開盤已越過／優於掛單價' if eo['filled_at_open'] else '在觸發那根 M1 中途成交'} |"]
                if eo else []),
              f"| 入場成交 | {_fmt_t(t['entry_time'])} @ {_fmt_x(t['entry_price'])} |",
              f"| 手數 | {t['lots']}" + (f"（開倉手數；最後一次平倉 {t['exit_lots']} 手）" if parts else "") + " |",
              *([f"| 分批平倉 | " + "；".join(
                  f"{_fmt_t(x['time'])} 平 {x['lots']} 手 @ {_fmt_x(x['price'])}（比例 {x['fraction']}，剩 {x['lots_after']} 手，"
                  f"信號 {_fmt_t(x['signal_time'])}）" for x in parts) + " |"] if parts else []),
              *([f"| 分批要求 | 平倉比例 {t['exit_fraction']}：剩下的不足最小手，整筆全平 |"] if t.get("exit_fraction") else []),
              f"| 倉位比例 | {t.get('size_factor', 1.0)} |",
              f"| 初始止損 / 止盈（未取整的原值） | {_fmt_x(t['initial_stop'])} / {_fmt_x(t['initial_target'])} |",
              f"| 中途改單 | {mods} |",
              f"| 出場時的止損 / 止盈（未取整的原值） | {_fmt_x(t['stop'])} / {_fmt_x(t['target'])} |",
              f"| 出場信號時刻 | {_fmt_t(t['exit_signal_time'])} |",
              f"| 出場成交 | {_fmt_t(t['exit_time'])} @ {_fmt_x(t['exit_price'])} |",
              f"| 出場原因 | {REASON_TEXT.get(t['exit_reason'], t['exit_reason'])}"
              f"{('（' + t['exit_note'] + '）') if t['exit_note'] else ''} |", ""]
        L += [f"### 入場信號時刻 {_fmt_t(sig)} 的指標快照", ""] + _snap_table(t["indicators"], labels) + [""]
        for j, x in enumerate(parts, 1):
            L += [f"### 第 {j} 次部分平倉信號時刻 {_fmt_t(x['signal_time'])} 的指標快照", ""] + \
                 _snap_table(x.get("indicators") or {}, labels) + [""]
        if t["exit_reason"] == "signal_close":
            L += [f"### 出場信號時刻 {_fmt_t(t['exit_signal_time'])} 的指標快照", ""] + \
                 _snap_table(t.get("exit_indicators") or {}, labels) + [""]
        gate._set_now(sig)
        for d in sh.data_rows:
            try:
                nb = eval_lookback(d.lookback, params)
            except ValueError:
                continue
            bars = gate.bars(d.tf, nb)
            L += [f"### 入場信號時刻 {_fmt_t(sig)} 看得到的 {d.tf}（最後 {len(bars)} 根，所需數據：{d.lookback}；{d.purpose}）",
                  ""] + _bars_table(bars, digits) + [""]
        n_m1 = int((m1_t + pd.Timedelta(minutes=1) <= exit_t).sum())
        g2 = Gate(m1.iloc[:n_m1])
        g2._set_now(exit_t)
        tf_all = g2.bars(rs.timeframe, 10**7)
        hold = tf_all[(tf_all["close_time"] > sig) & (tf_all["close_time"] <= exit_t)]
        L += [f"### 持倉期間的 {rs.timeframe}（信號之後到出場時刻 {_fmt_t(exit_t)} 之前已收盤的 {len(hold)} 根）", ""]
        L += (_bars_table(hold, digits) if len(hold) else ["（入場到出場之間沒有收盤的判定週期 K 線）"]) + [""]
        ent = pd.Timestamp(t["entry_time"])
        if eo:
            placed = pd.Timestamp(eo["placed_time"])
            win = m1[(m1_t >= placed) & (m1_t <= ent)]
            note = "掛單觸發、入場成交" + ("（開盤已越過／優於掛單價）" if eo["filled_at_open"] else "（這根中途觸及掛單價）")
            marks = {ent: note}
            marks[placed] = (marks[placed] + "；" if placed in marks else "") + "掛單生效（這根起檢查）"
            head = f"### 掛單觸發的 M1（從掛單生效那根 {_fmt_t(placed)} 列到觸發那根 {_fmt_t(ent)}，共 {len(win)} 根）"
            if len(win) > M1_MAX_ROWS:
                col = "ask" if t["direction"] == "long" else "bid"
                side = "high" if (eo["kind"] == "stop") == (t["direction"] == "long") else "low"
                ix = (win[f"{col}_{side}"].idxmax() if side == "high" else win[f"{col}_{side}"].idxmin())
                k2 = pd.Timestamp(win.loc[ix, "time"])
                marks[k2] = (marks[k2] + "；" if k2 in marks else "") + "觸發之前最接近掛單價的一根" if k2 != ent else marks[k2]
                keep = sorted({win.index[0], ix} | set(win.index[-M1_TAIL:]))
                head += f"；超過 {M1_MAX_ROWS} 根，只列生效那根、觸發一側極值所在的根和最後 {M1_TAIL} 根"
                win = win.loc[keep]
            L += [head, ""] + _m1_table(win, digits, marks) + [""]
        else:
            L += [f"### 入場成交那根 M1（{_fmt_t(ent)} 開盤）", ""] + \
                 _m1_table(m1[m1_t == ent], digits, {ent: "入場成交（開盤價）"}) + [""]
        for j, x in enumerate(parts, 1):
            pt = pd.Timestamp(x["time"])
            L += [f"### 第 {j} 次部分平倉成交那根 M1（{_fmt_t(pt)} 開盤，平 {x['lots']} 手）", ""] + \
                 _m1_table(m1[m1_t == pt], digits, {pt: "部分平倉成交（開盤價）"}) + [""]
        if t["exit_reason"] in TOUCH_REASONS:
            trig = exit_t - pd.Timedelta(minutes=1) if t["exit_reason"] == "end_of_data" else exit_t
            j = int((m1_t <= trig).sum())
            source = m1.iloc[max(0, j - RESAMPLE_TAIL):j]
            bars = m1_as_bars(source) if rs.timeframe == "M1" else resample(source, rs.timeframe)
            bar_open = bars["open_time"].iloc[-1]
            win = m1.iloc[:j][m1_t.iloc[:j] >= bar_open]
            note = "數據結束：按這根收盤價強平" if t["exit_reason"] == "end_of_data" else "觸發所在的這根 M1"
            marks = {trig: note}
            head = (f"### 出場觸發的 M1（從觸發所在那根 {rs.timeframe}（{_fmt_t(bar_open)} 開盤）的第一根 M1 "
                    f"列到觸發那根 {_fmt_t(trig)}，共 {len(win)} 根）")
            if len(win) > M1_MAX_ROWS:
                hi = (win[["bid_high", "ask_high"]].max(axis=1)).idxmax()
                lo = (win[["bid_low", "ask_low"]].min(axis=1)).idxmin()
                keep = sorted({hi, lo} | set(win.index[-M1_TAIL:]))
                for ix, lab in ((hi, "這段的最高價所在"), (lo, "這段的最低價所在")):
                    k = pd.Timestamp(win.loc[ix, "time"])
                    marks[k] = (marks[k] + "；" if k in marks else "") + lab
                head += f"；超過 {M1_MAX_ROWS} 根，只列最高價、最低價所在的根和最後 {M1_TAIL} 根"
                win = win.loc[keep]
            L += [head, ""] + _m1_table(win, digits, marks) + [""]
        else:
            L += [f"### 出場成交那根 M1（{_fmt_t(exit_t)} 開盤）", ""] + \
                 _m1_table(m1[m1_t == exit_t], digits, {exit_t: "出場成交（開盤價）"}) + [""]
        L += _checklist(sh)
    out_dir = Path(out_dir) if out_dir else code_dir / SAMPLE_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"抽查-v{rep.version}-{now:%Y%m%d-%H%M%S}.md"
    if allp:
        cutoff = max(pd.Timestamp(t["exit_time"]) + pd.Timedelta(minutes=1) for t in allp)
        cutoff = min(cutoff, rs.end)
        platform_context = build_platform_sizing_context(
            trades, allp, spec=rs.spec, cost=rs.kwargs["cost"], sizing=rs.kwargs["sizing"],
            initial_balance=rs.kwargs["initial_balance"], start_time=rs.start, cutoff_time=cutoff,
        )
        platform_context["verification_sizing"] = active_sizing
        platform_context["verification_sizing_source"] = rs.sizing_source
        L += _platform_sizing_lines(platform_context)
        npz_path, manifest_path = write_ohlc_evidence(
            rs.m1, path.with_suffix(".npz"), symbol=rs.symbol,
            tuning_start=rs.start, tuning_end=rs.end, warmup_start=rs.warm,
            cutoff_exclusive=cutoff, timeframes=tuple({d.tf for d in sh.data_rows} | {rs.timeframe}),
            platform_context=platform_context,
            rounding_contract=build_rounding_contract(digits),
            last_exit_reason=max(allp, key=lambda t: (pd.Timestamp(t["exit_time"]), t["trade_id"]))["exit_reason"],
        )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        L += ["## 獨立核對用 OHLC 附件", "",
              f"原始連續 M1 bid/ask OHLC 與規則單所需週期的已收盤 OHLC：`{npz_path.name}`；資料說明、取整契約及 SHA-256：`{manifest_path.name}`。",
              "止盈與 limit 掛單的實際穿價點數見 manifest 的 `platform_context.applied_trade_through.trade_through_pips`。同處的 `offset_price` 與 `epsilon_price` 以報價為單位。",
              f"暖機請求下界 {_fmt_t(rs.warm)}；實際首根 M1、各週期首末根與行數見 manifest 的 `timeframe_bounds`。",
              f"M1 僅含開盤早於截止 {_fmt_t(cutoff)}（不含）的來源列；附件保留來源缺口，不保證首根恰落在暖機下界。",
              "高週期首根可能是跨越暖機下界的部分 bar；manifest 標示實際邊界，不表示已濾除更早來源列。bar 只有在名義收盤時間不晚於判定時間時才可作歷史；判定 bar 還須開盤時間不早於調參起點。",
              "附件時間均為 UTC。平台 M5/M15/H1 以 UTC 分桶，H4/D1 使用紐約 17:00 交易日界（DST 自動換算）；策略自定義日界依規則單，不能假設與平台分桶日界相同。",
              f"附件最後一根 M1 開盤於 {_fmt_t(manifest.get('last_m1_open_time'))}（manifest 的 `last_m1_open_time`）；"
              "最後一筆抽樣成交是「數據結束強平」時，截止時刻可比最後一根 M1 的收盤晚至多 1 分鐘（見 manifest 的 `cutoff_contract`）。",
              "高週期 OHLC 由同一段 M1 按平台時間分桶規則合成，不包含策略指標或交易結果；超過 128 MiB 時抽查會拒絕輸出，不會截斷資料。", ""]
    path.write_text("\n".join(L), encoding="utf-8")
    return path
