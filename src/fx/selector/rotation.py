"""Replay existing shadow events for one symbol, with no trading or selection authority."""
from __future__ import annotations

import json
import math
import os
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from ..shadow.readonly import LedgerReadError, pipeline_ids, read_committed, utc_stamp

DRAWS = 1000
SEED = 0
MINUTE = pd.Timedelta(minutes=1)
WARNING = "僅供研究，可含演練管道。只計共同時段的已平倉淨點數，不含浮動損益，不改掛載或送單。"


def _snapshot(root, name, *, details):
    def read(db, config, status):
        last, = db.execute("SELECT max(time) FROM bars").fetchone()
        symbol = config.get("symbol")
        if not isinstance(symbol, str) or not symbol or type(last) is not int:
            raise LedgerReadError("缺少品種或行情")
        item = dict(id=name, symbol=symbol, version=config.get("version"), strategy=config.get("strategy"),
                    start=utc_stamp(config.get("start")).isoformat(),
                    latest_bar=pd.Timestamp(last, unit="ns", tz="UTC").isoformat(),
                    state=status.get("state"))
        if not details:
            return item
        execution = status.get("execution")
        if not isinstance(execution, dict) or not {"position", "order", "pending"} <= execution.keys():
            raise LedgerReadError("缺少持倉或掛單狀態")
        item["execution"] = execution
        for kind in ("trades", "orders"):
            item[kind] = [json.loads(row) for row, in db.execute(
                "SELECT row FROM ledger WHERE kind=? ORDER BY seq", (kind,))]
        if type(execution.get("n_closed")) is not int or execution["n_closed"] != len(item["trades"]):
            raise LedgerReadError("平倉筆數與帳本不符")
        return item
    return read_committed(root, name, read)


def inventory(root: Path) -> dict:
    rows = []
    for name in pipeline_ids(root):
        try:
            rows.append(_snapshot(root, name, details=False))
        except LedgerReadError as exc:
            rows.append({"id": name, "error": str(exc)})
    return {"available": rows, "warning": WARNING}


@dataclass
class _Minute:
    # Signals and fills in the same minute are processed before the next decision.
    busy_delta: int = 0
    releases: int = 0
    exits: list[tuple[int, float]] = field(default_factory=list)


def _events(item, index, start, end, events):
    """Record each intent until its terminal event. Overlapping locks are additive."""
    def lock(signal, finish=None):
        if signal <= end:
            events[signal].busy_delta += 1
        if finish is not None:
            if finish < signal:
                raise ValueError("結束早於信號")
            if finish <= end:
                events[finish].busy_delta -= 1
                events[finish].releases += 1

    def stamp(row, key):
        when = utc_stamp(row[key])
        if when != when.floor("min"):
            raise ValueError("需要分鐘時間戳")
        return when

    try:
        for trade in item["trades"]:
            signal, entry, exit_at = (stamp(trade, key) for key in ("signal_time", "entry_time", "exit_time"))
            if not signal <= entry <= exit_at or trade.get("symbol", item["symbol"]) != item["symbol"]:
                raise ValueError("成交時序或品種有誤")
            lock(signal, exit_at)
            if signal >= start and exit_at <= end:
                pips = trade["pnl_pips"]
                if type(pips) not in (int, float) or not math.isfinite(pips):
                    raise ValueError("成交點數無效")
                events[exit_at].exits.append((index, float(pips)))
        for order in item["orders"]:
            lock(stamp(order, "signal_time"), stamp(order, "end_time"))
        for key in ("position", "order", "pending"):
            active = item["execution"][key]
            if active is not None:
                lock(stamp(active, "signal_time"))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise LedgerReadError(f"{item['id']} 的成交或掛單紀錄不完整") from exc


@dataclass(frozen=True)
class Trial:
    window: int
    min_trades: int
    hold_days: int
    buffer_pips: float

    def __post_init__(self):
        if any(type(v) is not int for v in (self.window, self.min_trades, self.hold_days)):
            raise ValueError("窗口、最少筆數及持有天數須為整數")
        if not 1 <= self.window <= self.min_trades or self.hold_days < 0:
            raise ValueError("窗口至少一筆，最少筆數不得小於窗口，持有天數不得為負")
        if (type(self.buffer_pips) not in (int, float) or not math.isfinite(self.buffer_pips)
                or self.buffer_pips < 0):
            raise ValueError("切換差距須為非負有限點數")


def simulate(items: list[dict], trial: Trial) -> dict:
    """At T, use only events before T. Never backfill a decision made while busy."""
    items = sorted(items, key=lambda item: item["id"])
    names = [p["id"] for p in items]
    if len(names) < 2 or len(set(names)) != len(names):
        raise ValueError("請選擇至少兩條不同管道")
    if len({p["symbol"] for p in items}) != 1:
        raise ValueError("同一次試算只可選擇同一品種")
    start = max(utc_stamp(p["start"]) for p in items)
    end = min(utc_stamp(p["latest_bar"]) for p in items)
    result = dict(symbol=items[0]["symbol"], start=start.isoformat(), end=end.isoformat(),
                  trial=vars(trial), warning=WARNING, ok=False, decisions=[], methods=None,
                  pipelines=[{k: p.get(k) for k in ("id", "strategy", "version", "state")} for p in items])
    if start >= end:
        return dict(result, reason="沒有共同影子時段")
    events = defaultdict(_Minute)
    for i, item in enumerate(items):
        _events(item, i, start, end, events)
    history = [[] for _ in items]
    rng = np.random.default_rng(SEED)
    selected = fixed = random_picks = None
    changed_at = last_change = None
    random_net = np.zeros(DRAWS)
    net = fixed_net = equal_net = 0.0
    switches = post_exits = locked = busy = 0
    for minute, event in sorted(events.items()):
        busy += event.busy_delta
        for i, pips in event.exits:
            history[i].append(pips)
            if selected is not None:
                # The previous choice owns all complete trades up to this cutoff.
                post_exits += 1
                if selected == i:
                    net += pips
                if fixed == i:
                    fixed_net += pips
                equal_net += pips / len(items)
                random_net[random_picks == i] += pips
        at = minute + MINUTE
        if not event.releases or at > end or min(map(len, history)) < trial.min_trades:
            continue
        if busy:
            locked += 1
            continue
        scores = [math.fsum(h[-trial.window:]) / trial.window for h in history]
        best = max(range(len(items)), key=scores.__getitem__)
        if selected is None:
            selected = fixed = best
            changed_at = at
            reason = "首次選取"
        elif selected == best:
            reason = "維持原管道"
        elif (at - changed_at).days < trial.hold_days:
            reason = "未滿最短持有期"
        elif scores[best] - scores[selected] <= trial.buffer_pips:
            reason = "未超過切換差距"
        else:
            switches += 1
            selected = best
            changed_at = at
            reason = "切換管道"
        # Random paths obey the same flat and minimum-holding rules.
        draws = rng.integers(len(items), size=DRAWS)
        if random_picks is None:
            random_picks = draws
            last_change = np.full(DRAWS, at.value, dtype=np.int64)
        elif trial.hold_days <= (at - start).days:
            allowed = (at.value - last_change) // pd.Timedelta(days=1).value >= trial.hold_days
            update = allowed & (draws != random_picks)
            random_picks[update] = draws[update]
            last_change[update] = at.value
        result["decisions"].append(dict(at=at.isoformat(), selected=names[selected],
                                        scores=dict(zip(names, scores)), reason=reason))
    for p, h in zip(result["pipelines"], history):
        p.update(closed=len(h), missing=max(0, trial.min_trades - len(h)))
    result.update(switches=switches, blocked_events=locked, outstanding=busy > 0,
                  evaluated_exits=post_exits)
    if selected is None:
        missing = any(p["missing"] for p in result["pipelines"])
        return dict(result, reason="完整平倉樣本不足" if missing else "樣本齊備後尚無共同空倉的切換時點")
    if not post_exits:
        return dict(result, reason="首次選取後尚無完整平倉，無法比較")
    result.update(ok=True, fixed=names[fixed], random_draws=DRAWS, seed=SEED,
                  methods=dict(rotation=net, fixed=fixed_net, equal_all=equal_net,
                               random_median=float(np.median(random_net)),
                               random_p05=float(np.percentile(random_net, 5)),
                               random_p95=float(np.percentile(random_net, 95))))
    return result

def read_report(root, names, trial):
    if len(set(names)) < 2 or len(set(names)) != len(names):
        raise ValueError("請選擇至少兩條不同管道")
    if not set(names).issubset(pipeline_ids(root)):
        raise ValueError("有管道不存在，請重讀清單")
    return simulate([_snapshot(root, name, details=True) for name in names], trial)


def query(root: Path, params: dict) -> dict:
    """No parameters lists journals. Trials always require all four explicit inputs."""
    if not params:
        return inventory(root)
    if set(params) != {"pipelines", "window", "min_trades", "hold_days", "buffer_pips"}:
        raise ValueError("請指定管道、窗口、最少筆數、持有天數和切換差距")
    try:
        numbers = [int(params[key]) for key in ("window", "min_trades", "hold_days")]
        gap = float(params["buffer_pips"])
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("試算參數格式錯誤") from exc
    return read_report(root, params["pipelines"].split(","), Trial(*numbers, gap))


def shadow_root(settings: dict | None = None) -> Path:
    from ..data import config
    cfg = config.settings() if settings is None else settings
    configured = (cfg.get("shadow") or {}).get("directory")
    value = os.environ.get("FX_SHADOW_DIR") or configured or "data/shadow"
    path = Path(value)
    if path.is_absolute():
        return path
    if path.parts[:1] == ("data",):
        return config.data_dir().joinpath(*path.parts[1:])
    return config.ROOT / path


def command(args):
    options = {k: getattr(args, k) for k in ("window", "min_trades", "hold_days", "buffer_pips")
               if getattr(args, k) is not None}
    if args.pipelines:
        options["pipelines"] = ",".join(args.pipelines)
    try:
        report = query(shadow_root(), options)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
        return
    print(WARNING)
    if "available" in report:
        for row in report["available"]:
            print(row["id"], row.get("symbol") or row.get("error"), row.get("latest_bar", ""))
        return
    print(report["symbol"], report["start"], "至", report["end"])
    for row in report["pipelines"]:
        print(row["id"], "完整平倉", row.get("closed", "—"), "尚缺", row.get("missing", "—"))
    if not report["ok"]:
        print(report["reason"])
        return
    m = report["methods"]
    print(f"切換 {report['switches']} 次，輪換 {m['rotation']:.2f} 點，固定 {report['fixed']} "
          f"{m['fixed']:.2f} 點，等權 {m['equal_all']:.2f} 點，隨機中位數 {m['random_median']:.2f} 點")
    if report["outstanding"]:
        print("共同截止時仍有未完結的部位或指令")


def add_args(parser):
    parser.add_argument("pipelines", nargs="*", help="至少兩條同品種管道，省略所有參數則列清單")
    parser.add_argument("--window", help="最近完整平倉筆數")
    parser.add_argument("--min-trades", help="每條管道最少完整平倉筆數")
    parser.add_argument("--hold-days", help="最短持有天數")
    parser.add_argument("--buffer-pips", help="切換所需超過的平均淨點數差距")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=command)
