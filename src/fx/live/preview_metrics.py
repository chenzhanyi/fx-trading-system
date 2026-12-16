"""唯讀試算的純函數。影子盈虧以美元計價，UTC 日報酬含未平倉部位。"""
from __future__ import annotations

from collections.abc import Mapping
import math
from numbers import Real

import numpy as np
import pandas as pd

from ..backtest.costs import CostModel
from ..shadow.readonly import utc_stamp
from ..shadow.runner import _expected


def number(value, label):
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
        raise ValueError(f"{label}缺少有效數值")
    return float(value)


def positive(value, label):
    result = number(value, label)
    if result <= 0:
        raise ValueError(f"{label}必須大於零")
    return result


def shadow_equity(snapshot: dict, cutoff, *, closures=()) -> dict:
    """從實際登記後每根已收 M1 的收盤價估值，核對期末餘額與權益。沒有成交的完整交易日也保留。

    引擎在原始 M1 開盤時刻記下該根成交。當根先入帳分批／尾筆，再用出場側報價估值剩餘手數。
    已成交成本反映在成交價及淨損益。浮動沿用影子引擎的買賣價與成本模型。
    """
    cfg, status, market = snapshot["config"], snapshot["status"], snapshot["market"]
    start, as_of, cutoff = utc_stamp(cfg["start"]), utc_stamp(status["as_of"]), utc_stamp(cutoff)
    if cfg.get("simulated") is not False or not start < as_of <= cutoff:
        raise ValueError("欠缺實時影子期或同一截點的行情")
    spec, cost = cfg["spec"], cfg["cost"]
    if spec.get("quote_currency") != "USD" or not {"mode", "slippage_pips"} <= cost.keys():
        raise ValueError("缺少直接美元計價或成交成本")
    contract = positive(spec["contract_size"], "合約規格")
    pip = positive(spec["pip_size"], "每點價格")
    if not math.isclose(positive(spec["pip_value_usd"], "美元點值"), pip * contract):
        raise ValueError("點值與美元合約不符")
    balance0 = positive(cfg["initial_balance"], "初始資金")
    market = market.loc[market["time"] >= start]
    times = pd.DatetimeIndex(market["time"])
    minute = pd.Timedelta(minutes=1)
    if (times.empty or times.tz is None or not times.is_monotonic_increasing or not times.is_unique
            or not times.equals(times.floor("min")) or times[-1] + minute != as_of):
        raise ValueError("影子行情的先後次序或截止時刻不符")
    minutes = pd.date_range(start, cutoff.floor("min"), freq="min", inclusive="left")
    required = minutes[_expected(minutes, spec["session"], closures)]
    if not required.isin(times).all():
        raise ValueError("應收行情有缺口，無法確認逐根權益")
    for col in ("bid_close", "ask_close"):
        quotes = market[col].to_numpy(dtype=float)
        if not np.isfinite(quotes).all() or (quotes <= 0).any():
            raise ValueError("收盤買賣價缺失")
    if (market["ask_close"] < market["bid_close"]).any():
        raise ValueError("收盤買賣價倒置")
    adjusted = CostModel(**cost).apply(market, pip)
    bid, ask = (adjusted[col].to_numpy(dtype=float) for col in ("bid_close", "ask_close"))
    settled, floating = np.zeros(len(times)), np.zeros(len(times))
    exposure = np.zeros(len(times), dtype=bool)
    trades, state = snapshot["trades"], status["execution"]
    if type(state.get("n_closed")) is not int or state["n_closed"] != len(trades) or "position" not in state:
        raise ValueError("完整平倉帳或期末持倉缺失")

    def bar_index(value):
        stamp = utc_stamp(value)
        if stamp not in times:
            raise ValueError("交易生命週期落在登記前或缺報價的時刻")
        return times.get_loc(stamp)

    seen, prior_end = set(), -1
    lifecycles = [(t, True) for t in trades]
    if state["position"] is not None:
        lifecycles.append((state["position"], False))
    for trade, closed in lifecycles:
        tid = trade["trade_id"]
        if type(tid) is not int or tid in seen or trade["direction"] not in ("long", "short"):
            raise ValueError("成交編號重複或方向不明")
        seen.add(tid)
        first = bar_index(trade["entry_time"])
        end = bar_index(trade["exit_time"]) if closed else len(times)
        if not prior_end <= first <= end:
            raise ValueError("同一影子帳的交易時段重疊或次序不符")
        prior_end = end
        direction = 1 if trade["direction"] == "long" else -1
        mark = bid if direction == 1 else ask
        price = positive(trade["entry_price"], "入場價")
        lots = positive(trade.get("entry_lots", trade["lots"]), "完整入場手數")
        partial_net, cursor = 0.0, first
        for part in trade.get("partial_exits") or ():
            step = bar_index(part["time"])
            qty = positive(part["lots"], "部分平倉手數")
            amount = number(part["pnl_usd"], "部分平倉淨額")
            if (not cursor <= step <= end or qty >= lots or number(part["cost_usd"], "部分成本") < 0
                    or not math.isclose(lots - qty, number(part["lots_after"], "剩餘手數"), abs_tol=1e-10)):
                raise ValueError("部分平倉的成本、手數或時刻不符")
            floating[cursor:step] = (mark[cursor:step] - price) * direction * contract * lots
            settled[step] += amount
            partial_net += amount
            lots, cursor = part["lots_after"], step
        floating[cursor:end] = (mark[cursor:end] - price) * direction * contract * lots
        exposure[first:min(end + 1, len(times))] = True
        if closed:
            if number(trade["cost_usd"], "完整交易成本") < 0:
                raise ValueError("完整交易成本不符")
            settled[end] += number(trade["pnl_usd"], "完整交易淨額") - partial_net
        elif not math.isclose(lots, number(trade["lots"], "期末手數"), abs_tol=1e-10):
            raise ValueError("期末手數不符")

    balances = balance0 + settled.cumsum()
    equity = balances + floating
    if (not np.isfinite(equity).all() or not np.isclose(balances[-1], number(state["balance"], "期末餘額"),
                                                        rtol=1e-10, atol=1e-8)
            or not np.isclose(equity[-1], number(state["equity"], "期末權益"), rtol=1e-10, atol=1e-8)):
        raise ValueError("逐根計算與影子期末帳不符")
    peaks = np.maximum.accumulate(np.maximum(equity, balance0))
    dd = float(np.max((peaks - equity) / peaks) * 100)
    frame = pd.DataFrame({"equity": equity, "exposed": exposure}, index=times)
    daily = frame.groupby(times.normalize()).agg({"equity": "last", "exposed": "any"})
    previous = daily.equity.shift(1, fill_value=balance0)
    if (previous <= 0).any():
        raise ValueError("日初權益不足，無法計日報酬")
    daily["net_return"] = (daily.equity - previous) / previous
    # 加入當天不是完整 UTC 日，不灌第一天。當日未結束的浮動仍須計入最大回撤。
    daily = daily[(daily.index >= start.ceil("D")) & (daily.index < cutoff.normalize())]
    return {"curve": frame, "drawdown_pct": dd,
            "daily": {d.date().isoformat(): {"return": float(r.net_return), "exposed": bool(r.exposed)}
                      for d, r in daily.iterrows()},
            "closed": len(trades), "net_usd": math.fsum(t["pnl_usd"] for t in trades)}


def correlations(candidate: Mapping, members: Mapping, weights: Mapping, *, days: int, exposure_days: int,
                 actual: Mapping | None = None) -> dict:
    """取最近一組共同 UTC 交易日。可用完整實盤日報額外覆核，同項取較大的絕對值。"""
    if not members:
        raise ValueError("現有組合為空，首條策略需人工評估")
    if set(weights) != set(members):
        raise ValueError("缺少同帳號、同版本的核准風險權重")
    member_ids = list(members)
    w = np.array([positive(weights[k], "核准權重") for k in member_ids])
    if days < 2 or not 1 <= exposure_days <= days:
        raise ValueError("有效交易日或暴露日條件無效")
    series = [candidate, *(members[k] for k in member_ids)]
    if actual is not None:
        if set(actual) != {"portfolio", "members"} or set(actual["members"]) != set(members):
            raise ValueError("實盤日報與組合成員不符")
        series += [actual["portfolio"], *(actual["members"][k] for k in member_ids)]
    common = sorted(set.intersection(*(set(s) for s in series)))[-days:]
    if len(common) < days:
        raise ValueError(f"共同有效交易日只有 {len(common)} 日")
    matrix, exposed_counts = [], []
    for s in series:
        values, exposed = [], 0
        for day in common:
            row = s[day]
            value = number(row["return"], "日報酬")
            if type(row.get("exposed")) is not bool or (row["exposed"] is False and value != 0):
                raise ValueError("空倉或暴露證據不符")
            exposed += row["exposed"]
            values.append(value)
        if exposed < exposure_days:
            raise ValueError(f"有風險暴露只有 {exposed} 日")
        matrix.append(np.array(values))
        exposed_counts.append(exposed)

    def pearson(other):
        a, b = matrix[0], other
        if a.max() == a.min() or b.max() == b.min():
            raise ValueError("日報酬無變異，無法計相關性")
        return abs(number(np.corrcoef(a, b)[0, 1], "相關性"))

    n = len(member_ids)
    shadow = matrix[1:1 + n]
    portfolio = pearson(np.average(shadow, axis=0, weights=w))
    individual = {key: pearson(s) for key, s in zip(member_ids, shadow)}
    if actual is not None:
        portfolio = max(portfolio, pearson(matrix[n + 1]))
        for key, s in zip(member_ids, matrix[n + 2:]):
            individual[key] = max(individual[key], pearson(s))
    return {"portfolio": portfolio, "members": individual, "days": days, "start": common[0], "end": common[-1],
            "exposure_days": dict(zip(["candidate", *member_ids], exposed_counts)), "includes_actual": actual is not None}
