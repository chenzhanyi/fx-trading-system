"""python -m fx bridge sim：命令行驅動模擬 EA。"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pandas as pd

from . import sim


def add_sim_args(p):
    p.add_argument("--url", help="接收端地址，默認 http://127.0.0.1:<bridge.port>")
    p.add_argument("--token-file", help="共享令牌文件（不給就用環境變量 FX_BRIDGE_TOKEN；都沒有就不帶令牌）")
    p.add_argument("--symbols", nargs="+", default=["EURUSD"],
                   help="系統品種[:券商品種名]，例如 EURUSD XAUUSD:XAUUSD.m")
    p.add_argument("--hours", type=float, default=3.0, help="重放多少小時（默認 3）")
    p.add_argument("--speed", type=float, default=60.0, help="加速倍數（默認 60：一分鐘一秒；0 = 不等待）")
    p.add_argument("--tail-minutes", type=float, default=0.0, help="重放完再按真實時間走幾分鐘")
    p.add_argument("--weeks-back", type=int, help="取幾週前的歷史（默認自動：落在 2023 年及以前的最近一週）")
    p.add_argument("--server-offset", type=float, default=2.0, help="模擬券商服務器時差（小時，默認 +2）")
    p.add_argument("--switch-at", type=float, help="重放到第幾分鐘時切換時差（模擬夏令時）")
    p.add_argument("--switch-offset", type=float, default=3.0, help="切換後的時差（小時）")
    p.add_argument("--disconnect", action="append", default=[], metavar="起分鐘+分鐘數",
                   help="斷線：例如 60+15 表示重放到第 60 分鐘起斷 15 分鐘；可重複")
    p.add_argument("--shuffle", type=float, default=0.0, help="亂序概率")
    p.add_argument("--dup", type=float, default=0.0, help="重複發送概率")
    p.add_argument("--bad", type=float, default=0.0, help="壞包概率")
    p.add_argument("--digits", action="append", default=[], metavar="品種=位數", help="EA 報的小數位數（演示不一致告警）")
    p.add_argument("--backfill-days", type=int, default=1, help="EA 的回補上限天數（默認 1）")
    p.add_argument("--pc-skew", type=int, default=0, help="EA 電腦時鐘偏差（秒）")
    p.add_argument("--server-name", default="Sim-Broker-Demo")
    p.add_argument("--company", default="Sim Broker Ltd（模擬）")
    p.add_argument("--seed", type=int, default=0)


def run_sim(args):
    from ..data import config
    st = config.settings()
    url = args.url or f"http://127.0.0.1:{(st.get('bridge') or {}).get('port', 8790)}"
    token = None
    if args.token_file:
        token = Path(args.token_file).read_text(encoding="utf-8").strip()
    elif os.environ.get("FX_BRIDGE_TOKEN"):
        token = os.environ["FX_BRIDGE_TOKEN"].strip()
    specs = config.symbols()
    digits_over = dict(x.split("=", 1) for x in args.digits)
    now0 = int(time.time())
    H = int(args.hours * 3600)
    if args.speed > 0:
        v_end = now0 + int(H / args.speed)
    else:
        v_end = now0
    v_start = v_end - H
    tail_until = v_end + int(args.tail_minutes * 60) if args.tail_minutes else None
    weeks = sim.week_shift(pd.Timestamp(v_end, unit="s", tz="UTC"), args.hours, args.weeks_back)
    shift = weeks * 7 * 86400
    lo = pd.Timestamp(v_start - args.backfill_days * 86400 - 3600 - shift, unit="s", tz="UTC")
    hi = pd.Timestamp((tail_until or v_end) + 180 - shift, unit="s", tz="UTC")
    syms = []
    for item in args.symbols:
        name, _, brk = item.partition(":")
        if name not in specs:
            sys.exit(f"config/symbols.yaml 沒有品種 {name}")
        dg = int(digits_over.get(name, specs[name]["digits"]))
        try:
            df = sim.load_history(config.data_dir(), name, lo, hi)
        except ValueError as e:
            sys.exit(f"模擬器沒有運行：{e}")
        if df.empty:
            sys.exit(f"{name} 在 {lo} 至 {hi} 沒有歷史數據")
        syms.append(sim.SimSymbol(brk or name, name, dg, sim.prepare(df, shift, dg)))
    faults = sim.Faults(seed=args.seed, shuffle=args.shuffle, dup=args.dup, bad=args.bad)
    for d in args.disconnect:
        a, _, n = d.partition("+")
        faults.disconnect.append((v_start + int(float(a) * 60), v_start + int((float(a) + float(n or 15)) * 60)))
    switch = None
    if args.switch_at is not None:
        switch = (v_start + int(args.switch_at * 60), int(args.switch_offset * 3600))
    ea = sim.SimEA(sim.Transport(url, token), syms, server=args.server_name, company=args.company,
                   offset_s=int(args.server_offset * 3600), offset_switch=switch, pc_skew_s=args.pc_skew,
                   backfill_days=args.backfill_days, faults=faults,
                   log=lambda s: print("  " + s, flush=True))
    print(f"模擬 EA：{', '.join(s.broker for s in syms)} → {url}；歷史取自 {lo:%Y-%m-%d %H:%M} 至 {hi:%Y-%m-%d %H:%M}"
          f"（UTC，整體平移 {weeks} 週）；重放 {args.hours} 小時，加速 {args.speed or '不等待'}", flush=True)
    stats = ea.run(v_start, v_end, speed=args.speed, tail_until=tail_until)
    print("完成：" + "，".join(f"{k} {v}" for k, v in stats.items()), flush=True)
