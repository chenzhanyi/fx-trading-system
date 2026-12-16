#!/usr/bin/env python3
"""實盤並軌 P4：Demo02 模擬帳戶上的組合風控驗收（由人手執行；只用演練管道、0.01 手，結束時自動清倉）。

做法：本腳本在本進程內起一個網關（與 `fx live gateway run` 同一份程式、同一個帳本與端口），
只在本進程內明確覆蓋三樣東西，倉庫裡的設定檔一個字都不改：
  - 總開關 send_enabled = true（只在本進程內）；
  - 只啟用兩條演練管道（drill-demo-a / drill-demo-b，固定 0.01 手）；
  - 兩條限制收緊到一定會觸發：最多持倉數 = 2（人手單、孤兒單不計入額度）；單筆風險% = 10 美元 ÷ 淨值；
  - 第 6 步才把 a 的策略最大回撤臨時調到約 0.01 美元（點差就會觸發），驗完立即還原並人工恢復。
其餘數值照 settings.yaml 的 live_gateway.risk。下單 EA 照常經 relay-demo 連進來（端口同設定）。

驗收步驟（每步有時限，任一不過 ⟹ 立即清倉並以非零碼結束）：
  1. 預檢：收到 EA 快照、帳戶白名單、模擬帳戶、對沖規則、對賬完成、可送；演練管道名下沒有票據。
  2. 最多持倉數：a 要 L1、L2、L3（各 30 點止損）⟹ 開 2 張，L3 被擋（max_positions）。
  3. 被擋時減倉照常：L1 收緊止損 ⟹ 改單成功，L3 仍被擋。
  4. 條件消失就接著做：拿掉 L2 ⟹ 平倉，同一份目標的 L3 隨即開出。
  5. 單筆風險：b 要 S1（300 點止損 ≈ 30 美元 > 10 美元）⟹ 被擋（single_trade_risk），b 名下沒有票據。
  6. 策略最大回撤：a 的上限調到約 0.01 美元 ⟹ 熔斷（breaker_drawdown，記帳本）；L1 收緊照放、新的 L4 被擋；
     還原上限後 resume --strategy 同等的人工恢復 ⟹ 熔斷解除、峰值重設。
  7. 清倉：a、b 目標皆空 ⟹ 全部平掉；用帳本重算全部風控決定 ⟹ 一致。

用法（先在選單列停掉 order-gateway 服務；下單 EA 保持掛著）：
  .venv/bin/python scripts/archive/p4_demo_acceptance.py --plan     # 只印計劃與覆蓋值，不起網關
  .venv/bin/python scripts/archive/p4_demo_acceptance.py            # 真的跑（Demo02；約 2–4 分鐘）
跑完再在選單列啟動 order-gateway。中途 Ctrl-C ⟹ 一樣先清倉再退出。
"""
from __future__ import annotations

import argparse
import dataclasses
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import pandas as pd  # noqa: E402

from fx.bridge.httpd import ConfigError, check_config, load_token  # noqa: E402
from fx.data import config  # noqa: E402
from fx.live import drill, routing  # noqa: E402
from fx.live.gateway import ACTIVE, JOURNAL_FILE  # noqa: E402
from fx.live.gateway_http import acquire_lock, make  # noqa: E402
from fx.live.recorder import TargetRecorder  # noqa: E402
from fx.live.risk_gate import replay_decisions  # noqa: E402

A, B = "drill-demo-a", "drill-demo-b"
# 已平倉的 leg 會退役、同編號不重開 ⟹ 每次執行用新的 leg 後綴
TAG = time.strftime("%m%d%H%M", time.gmtime())
PIP = 0.0001
TARGET_RISK_USD = 10.0


class Fail(RuntimeError):
    pass


def wait(desc, cond, timeout=90.0, every=0.5):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(every)
    raise Fail(f"逾時：{desc}")


def emit(cfg, pipe, positions, pending=()):
    rec = TargetRecorder(cfg.targets_dir)
    last = rec.last(pipe)
    seq = 1 if last is None else last["seq"] + 1
    now = pd.Timestamp.now(tz="UTC")
    as_of = now.floor("min")
    if last is not None and as_of <= pd.Timestamp(last["as_of_bar"]):
        as_of = pd.Timestamp(last["as_of_bar"]) + pd.Timedelta(minutes=1)
    book = drill.build_book(pipe, seq, as_of, as_of + pd.Timedelta(minutes=30), list(positions), list(pending),
                            recorded_at=now)
    return rec.append_book(book)


class Run:
    def __init__(self, gw, cfg):
        self.gw, self.cfg = gw, cfg
        self.magic = {p: cfg.strategies[p].magic for p in (A, B)}
        self.sid = {p: cfg.strategies[p].strategy_id for p in (A, B)}
        self.results = []

    def tickets(self, pipe):
        with self.gw.lock:
            book = self.gw.book
            return [] if book is None else [o for o in book["orders"] if o["magic"] == self.magic[pipe]]

    def refused(self, pipe, leg, reason):
        with self.gw.lock:
            r = self.gw.risk.last_refusal.get(self.sid[pipe])
        return r is not None and r["leg_id"] == leg + TAG and reason in r["reasons"]

    def idle(self):
        with self.gw.lock:
            return not any(c["state"] in ACTIVE for c in self.gw.commands.values())

    def check(self, name, ok, detail=""):
        self.results.append((name, bool(ok), detail))
        print(("  ✓ " if ok else "  ✗ ") + name + (f"：{detail}" if detail else ""), flush=True)
        if not ok:
            raise Fail(name)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan", action="store_true", help="只印計劃，不起網關")
    args = ap.parse_args()

    st = config.settings()
    base = routing.load(st)
    if set(base.strategies) - {A, B}:
        print(f"提示：登記表另有策略 {sorted(set(base.strategies) - {A, B})}；本腳本只啟用兩條演練管道。")
    print(f"帳戶 {base.account.server} #{base.account.login}（必須是模擬帳戶）；端口 {base.bind}:{base.port}；"
          f"帳本 {base.directory}")
    print("本進程內覆蓋：總開關開；只啟用演練管道；最多持倉數 = 2；單筆風險% = 10 美元 ÷ 淨值；"
          "第 6 步臨時把 a 的策略最大回撤調到約 0.01 美元")
    if args.plan:
        return 0
    try:
        token = load_token(st.get("bridge") or {}, config.ROOT)
    except ConfigError as e:
        sys.exit(f"沒有共享令牌：{e}")
    errs = check_config(base.bind, base.port, token, [])
    if errs or not token:
        sys.exit("設定不合：" + "；".join(errs or ["沒有令牌"]))
    lock = acquire_lock(base.directory)                   # order-gateway 沒停 ⟹ 這裡就拒絕
    strategies = {p: dataclasses.replace(base.strategies[p], enabled=True, sizing="fixed", base_lots=0.01)
                  for p in (A, B)}
    # 第一階段：只算不送，拿淨值與現有票據數來定覆蓋值
    probe_cfg = dataclasses.replace(base, send_enabled=False, strategies=strategies)
    srv = make(probe_cfg, token=token)
    srv.start_periodic()
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    t.start()
    gw = srv.gateway
    try:
        print("等 EA 快照…", flush=True)
        wait("收到 EA 快照並完成對賬", lambda: gw.book is not None and gw.reconciled_boot == gw.book["boot"], 120)
        with gw.lock:
            equity = float(gw.book["funds"]["equity"])
            mags = {s.magic for s in strategies.values()}
            mine = [o for o in gw.book["orders"] if o["magic"] in mags]
            others = [o for o in gw.book["orders"] if o["magic"] not in mags]
        if mine:
            sys.exit(f"演練管道名下仍有票據 {[o['ticket'] for o in mine]}：先清掉（fx live drill emit --step 8）再跑")
        pct = round(TARGET_RISK_USD / equity * 100, 6)
        max_pos = 2                                       # 人手單、孤兒單不計入額度（2026-11-30 追加裁定）
        print(f"淨值 {equity}；人手單／孤兒單 {len(others)} 張（不計入額度）；最多持倉數 {max_pos}；"
              f"單筆風險% {pct}（≈ {TARGET_RISK_USD} 美元）")
    finally:
        srv.stop()
        srv.shutdown()
        srv.server_close()
        gw.close()

    risk = dataclasses.replace(base.risk, max_positions=max_pos, per_trade_risk_pct=min(pct, base.risk.max_open_risk_pct))
    cfg = dataclasses.replace(base, send_enabled=True, strategies=strategies, risk=risk)
    srv = make(cfg, token=token)
    srv.start_periodic()
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    t.start()
    gw = srv.gateway
    run = Run(gw, cfg)
    rc = 1
    try:
        print("1. 預檢", flush=True)
        wait("對賬完成且可送", lambda: gw.book is not None and gw.reconciled_boot == gw.book["boot"]
             and not gw.send_gates(), 120)
        run.check("可送（帳戶白名單、模擬帳戶、對沖規則、對賬）", True)
        p = float(next(s["bid"] for s in gw.book["symbols"] if s["sym"] == cfg.broker_symbol("EURUSD")))

        def leg(lid, stop_pips, side="long", ref=p):
            stop = ref - stop_pips * PIP if side == "long" else ref + stop_pips * PIP
            return drill._pos(lid + TAG, side, stop, None)

        print("2. 最多持倉數", flush=True)
        emit(cfg, A, [leg("L1", 30), leg("L2", 30), leg("L3", 30)])
        wait("L1、L2 開出且 L3 被擋", lambda: len(run.tickets(A)) == 2 and run.refused(A, "L3", "max_positions")
             and run.idle())
        run.check("開 2 張、L3 因持倉數上限被擋", len(run.tickets(A)) == 2)

        print("3. 被擋時減倉照常（收緊止損）", flush=True)
        tight = round(p - 20 * PIP, 5)
        emit(cfg, A, [leg("L1", 20), leg("L2", 30), leg("L3", 30)])
        wait("L1 止損收緊", lambda: any(abs(o["sl"] - tight) < 1e-6 for o in run.tickets(A)) and run.idle())
        time.sleep(6)
        run.check("收緊成功且 L3 仍被擋", len(run.tickets(A)) == 2 and run.refused(A, "L3", "max_positions"))

        print("4. 條件消失就接著做", flush=True)
        emit(cfg, A, [leg("L1", 20), leg("L3", 30)])
        wait("L2 平倉、L3 開出", lambda: len(run.tickets(A)) == 2 and run.idle()
             and any(c["leg_id"] == "L3" + TAG and c["action"] == "open" and c["state"] == "done"
                     for c in gw.commands.values()), 120)
        run.check("L2 平倉後 L3 隨即開出", True)

        print("5. 單筆風險", flush=True)
        emit(cfg, B, [leg("S1", 300, side="short")])
        wait("S1 被擋", lambda: run.refused(B, "S1", "single_trade_risk"))
        time.sleep(6)
        run.check("S1 因單筆風險被擋、b 名下沒有票據", run.tickets(B) == [])

        print("6. 策略最大回撤", flush=True)
        sid_a = run.sid[A]
        tiny = round(0.01 / equity * 100, 10)                # ≈ 0.01 美元：開倉付出的點差就會觸發
        with gw.lock:
            gw.cfg.strategies[A] = dataclasses.replace(gw.cfg.strategies[A], max_drawdown_pct=tiny)
        wait("a 觸發策略最大回撤熔斷", lambda: gw.risk.breaker_reason(sid_a) == "breaker_drawdown", 300)
        with gw.lock:
            stats = gw.risk.strategy_stats(gw.cfg.strategies[A])
        print(f"    a：已實現 {stats['realized']}，浮動 {stats['floating']}，峰值 {stats['peak']}，回撤 {stats['drawdown']}",
              flush=True)
        tight15 = round(p - 15 * PIP, 5)
        emit(cfg, A, [leg("L1", 15), leg("L3", 30), leg("L4", 30)])
        wait("L1 再收緊且 L4 被擋", lambda: any(abs(o["sl"] - tight15) < 1e-6 for o in run.tickets(A))
             and run.refused(A, "L4", "breaker_drawdown") and run.idle(), 120)
        time.sleep(6)
        run.check("熔斷時收緊照放、L4 因策略回撤被擋", len(run.tickets(A)) == 2
                  and any(e["data"]["rule"] == "drawdown" for e in gw.journal.events(kind="breaker_trip",
                                                                                   strategy=sid_a)))
        with gw.lock:
            gw.cfg.strategies[A] = dataclasses.replace(gw.cfg.strategies[A], max_drawdown_pct=None)
        ok, msg = gw.resume("P4 驗收：策略最大回撤實測後恢復", sid_a, by="acceptance")
        run.check("人工恢復解除策略回撤熔斷", ok and gw.risk.breaker_reason(sid_a) is None, msg)
        rc = 0
    except Fail as e:
        print(f"驗收失敗：{e}", flush=True)
    except KeyboardInterrupt:
        print("中斷：清倉後退出", flush=True)
    finally:
        print("7. 清倉", flush=True)
        try:
            emit(cfg, A, [])
            emit(cfg, B, [])
            wait("演練管道全部平掉", lambda: not run.tickets(A) and not run.tickets(B) and run.idle(), 180)
            print("  ✓ 已清倉", flush=True)
        except Fail as e:
            rc = 1
            print(f"  ✗ 清倉未完成（{e}）：請在選單列啟動 order-gateway 後執行 fx live drill emit --step 8", flush=True)
        except KeyboardInterrupt:                        # 清倉中再按 Ctrl-C：照樣收尾（停網關、釋放鎖），提示人工清倉
            rc = 1
            print("  ✗ 清倉被中斷：請在選單列啟動 order-gateway 後執行 fx live drill emit --step 8", flush=True)
        srv.stop()
        srv.shutdown()
        srv.server_close()
        gw.write_status(force=True)
        gw.close()
        lock.close()
    res = replay_decisions(cfg.directory / JOURNAL_FILE)
    print(f"帳本重算：風控決定 {res['decisions']} 筆、擋下 {res['refused']} 筆、不一致 {len(res['mismatches'])} 筆")
    if not res["ok"]:
        rc = 1
    print("P4 驗收" + ("通過" if rc == 0 else "未通過") + "。記得在選單列重新啟動 order-gateway。")
    return rc


if __name__ == "__main__":
    sys.exit(main())
