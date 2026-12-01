#!/usr/bin/env python3
"""實盤並軌 P5 補充：Demo02 模擬帳戶上的「掛單成交重錨、分批止盈」驗收（由人手執行；只用演練管道、0.01 手，結束時自動清倉）。

做法同 p4_demo_acceptance.py：本腳本在本進程內起一個網關（與 `fx live gateway run` 同一份程式、同一個帳本與端口），
只在本進程內明確覆蓋下面幾樣，倉庫裡的設定檔一個字都不改：
  - 總開關 send_enabled = true（只在本進程內）；
  - 只啟用兩條演練管道：a（掛單，基準 0.01 手）、b（分批，基準 0.02 手 ⟹ 兩段各 0.01 手）；
  - 最多持倉數 = 2、單筆風險% = 10 美元 ÷ 淨值（避免被組合風控誤擋；人手單、孤兒單不計入額度）。
目標書由本腳本照演練第 9～11 步的辦法自己造（用 drill 的 _pend／_pos／build_book），leg 編號帶每次執行的後綴 TAG
（已平倉的 leg 會退役、同編號不重開），所以不動 drill.py 的固定編號。

驗收步驟（每步有時限，任一不過 ⟹ 立即清倉並以非零碼結束）：
  1. 預檢：收到 EA 快照、帳戶白名單、模擬帳戶、對沖規則、對賬完成、可送；演練管道名下沒有票據。
  2. 掛單成交重錨：a 掛買入停損（掛單價 = ask + 2 點），止損 20 點、止盈 40 點（相對成交價），0.01 手。
     5 分鐘內沒成交 ⟹ 發新一版把掛單價挪到現價 ask + 0.5 點（記錄）；最多等約 15 分鐘。
     通過：券商端止損 = 成交價 − 20 點、止盈 = 成交價 + 40 點（誤差 0.1 點）；帳本有 fill 事件，成交價 ≠ 掛單價時有
     reanchor 指令；沒有重複票據。
  3. 兩段分批止盈：b 市價開 L:x0（0.01，止盈 = 成交價 + 3 點）與 L:r（0.01，不設止盈），止損都是各自成交價 − 20 點。
     10 分鐘內 x0 沒到止盈 ⟹ 發新一版把 x0 的止盈改到現價買價 + 1 點（改單，記錄）；最多等約 20 分鐘。
     通過：x0 在自己的止盈平倉、退役，之後兩輪目標都不重開；r 仍在、止損止盈不變；trade_closed 帶同一個 group。
  4. 重啟冪等：停掉本進程網關、在同一個帳本上重起，重發同一份目標（新 seq）⟹ 沒有新單、沒有改單。
  5. 清倉：a、b 目標皆空 ⟹ 全部平掉；用帳本重算全部風控決定 ⟹ 一致。

用法（先在選單列停掉 order-gateway 服務；下單 EA 保持掛著）：
  .venv/bin/python scripts/p5_demo_acceptance.py --plan     # 只印計劃與覆蓋值，不起網關
  .venv/bin/python scripts/p5_demo_acceptance.py            # 真的跑（Demo02；行情不動時最長約 40 分鐘）
跑完再在選單列啟動 order-gateway。中途 Ctrl-C ⟹ 一樣先清倉再退出。
"""
from __future__ import annotations

import argparse
import dataclasses
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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
PEND = "P" + TAG                       # 步驟 2 的掛單 leg
GRP = "L" + TAG                        # 步驟 3 的分批 group
X0, R = f"{GRP}:x0", f"{GRP}:r"
PIP = 0.0001
TOL = 1.0e-5 + 1e-9                    # 0.1 點
TARGET_RISK_USD = 10.0
SL_PIPS, TP_PIPS, X0_TP_PIPS = 20, 40, 3
BASE_LOTS = {A: 0.01, B: 0.02}         # b 的兩段各 0.5 ⟹ 各 0.01

PEND_MOVE_AFTER, PEND_TIMEOUT = 300, 900
X0_MOVE_AFTER, X0_TIMEOUT = 600, 1200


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
    book = drill.build_book(pipe, seq, as_of, as_of + pd.Timedelta(hours=2), list(positions), list(pending),
                            recorded_at=now)
    return rec.append_book(book)


def pend_leg(price):
    """買入停損：止損止盈相對成交價（anchor），掛單時先按掛單價擺。"""
    return drill._pend(PEND, "long", "stop", price, price - SL_PIPS * PIP, price + TP_PIPS * PIP,
                       anchor=drill._anchor(SL_PIPS, TP_PIPS))


def pend_filled_leg(price):
    return drill._pos(PEND, "long", price - SL_PIPS * PIP, price + TP_PIPS * PIP,
                      anchor=drill._anchor(SL_PIPS, TP_PIPS))


def tranche_legs(ref, x0_pips, x0_abs_tp=None):
    """ref：開倉時的參考價（只影響目標書裡的絕對價；實際止損止盈按各自成交價重錨）。x0_pips：x0 止盈距離（點）。
    x0_abs_tp：給了就把 x0 的止盈改成這個絕對價（不帶重錨距離）——行情走反時把止盈拉到現價附近，可低於成交價。"""
    if x0_abs_tp is None:
        x0 = drill._pos(X0, "long", ref - SL_PIPS * PIP, ref + x0_pips * PIP, anchor=drill._anchor(SL_PIPS, x0_pips),
                        tranche={"group": GRP, "fraction": 0.5, "index": 0})
    else:
        x0 = drill._pos(X0, "long", ref - SL_PIPS * PIP, x0_abs_tp, anchor=drill._anchor(SL_PIPS, None),
                        tranche={"group": GRP, "fraction": 0.5, "index": 0})
    r = drill._pos(R, "long", ref - SL_PIPS * PIP, None, anchor=drill._anchor(SL_PIPS, None),
                   tranche={"group": GRP, "fraction": 0.5, "index": None})
    return [x0, r]


class Run:
    def __init__(self, gw, cfg):
        self.gw, self.cfg = gw, cfg
        self.magic = {p: cfg.strategies[p].magic for p in (A, B)}
        self.sid = {p: cfg.strategies[p].strategy_id for p in (A, B)}
        self.sym = cfg.broker_symbol("EURUSD")
        self.results = []

    def tickets(self, pipe):
        with self.gw.lock:
            book = self.gw.book
            return [] if book is None else [o for o in book["orders"] if o["magic"] == self.magic[pipe]]

    def order(self, ticket):
        return next((o for o in self.tickets_all() if o["ticket"] == ticket), None)

    def tickets_all(self):
        with self.gw.lock:
            return [] if self.gw.book is None else list(self.gw.book["orders"])

    def closed(self, ticket):
        with self.gw.lock:
            return next((h for h in (self.gw.book or {}).get("closed", []) if h["ticket"] == ticket), None)

    def quote(self):
        with self.gw.lock:
            s = next(s for s in self.gw.book["symbols"] if s["sym"] == self.sym)
        return float(s["bid"]), float(s["ask"])

    def leg(self, pipe, lid):
        with self.gw.lock:
            c = self.gw.legs.get(self.sid[pipe], {}).get(lid)
            return None if c is None else dict(c)

    def retired(self, pipe, lid):
        with self.gw.lock:
            return lid in self.gw.retired.get(self.sid[pipe], set())

    def idle(self):
        with self.gw.lock:
            return not any(c["state"] in ACTIVE for c in self.gw.commands.values())

    def events(self, kind, pipe, leg=None):
        out = [e for e in self.gw.journal.events(kind=kind, strategy=self.sid[pipe])]
        return [e for e in out if leg is None or e["data"].get("leg_id") == leg]

    def n_commands(self, pipe, leg, actions=("open", "pending")):
        return len([e for e in self.events("command", pipe, leg) if e["data"]["action"] in actions])

    def n_commands_all(self):
        return len([e for e in self.gw.journal.events(kind="command")])

    def check(self, name, ok, detail=""):
        self.results.append((name, bool(ok), detail))
        print(("  ✓ " if ok else "  ✗ ") + name + (f"：{detail}" if detail else ""), flush=True)
        if not ok:
            raise Fail(name)

    def wait_with_move(self, desc, done, move_after, timeout, move, every=1.0):
        """等 done() 成立；經過 move_after 秒仍未成立就呼叫 move() 一次；總共最多 timeout 秒。"""
        t0 = time.time()
        moved, last_log = False, t0
        while time.time() - t0 < timeout:
            if done():
                return True
            el = time.time() - t0
            if not moved and el >= move_after:
                moved = True
                move()
            if time.time() - last_log >= 60:
                last_log = time.time()
                bid, ask = self.quote()
                print(f"    …等待{desc}（已 {int(el)} 秒；bid {bid} ask {ask}）", flush=True)
            time.sleep(every)
        raise Fail(f"逾時：{desc}")


def start(cfg, token):
    srv = make(cfg, token=token)
    srv.start_periodic()
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    t.start()
    return srv, srv.gateway


def stop(srv, gw, final=False):
    srv.stop()
    srv.shutdown()
    srv.server_close()
    if final:
        gw.write_status(force=True)
    gw.close()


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
    print("本進程內覆蓋：總開關開；只啟用演練管道；a 基準 0.01 手、b 基準 0.02 手（分兩段各 0.01）；"
          "最多持倉數 = 2；單筆風險% = 10 美元 ÷ 淨值")
    print("計劃（EURUSD、0.01 手、leg 後綴 " + TAG + "）：")
    print("  1. 預檢；演練管道名下沒有票據")
    print(f"  2. a 掛買入停損（ask + 2 點；止損 {SL_PIPS}／止盈 {TP_PIPS} 點相對成交價）；"
          f"{PEND_MOVE_AFTER // 60} 分鐘沒成交 ⟹ 掛單價挪到 ask + 0.5 點；最多等 {PEND_TIMEOUT // 60} 分鐘；"
          "驗券商止損止盈、fill／reanchor 事件、無重複票據")
    print(f"  3. b 分兩段市價開倉：{X0}（止盈成交價 + {X0_TP_PIPS} 點）、{R}（無止盈）；止損各自成交價 − {SL_PIPS} 點；"
          f"{X0_MOVE_AFTER // 60} 分鐘沒到止盈 ⟹ x0 止盈改到 bid + 1 點；最多等 {X0_TIMEOUT // 60} 分鐘；"
          "驗 x0 自己的止盈平倉、退役不重開（再發兩輪）、r 不動、trade_closed 帶 group")
    print("  4. 重啟網關（同一帳本）＋重發同一份目標 ⟹ 沒有新單、沒有改單")
    print("  5. 清倉；用帳本重算全部風控決定 ⟹ 不一致 0 筆")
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
    strategies = {p: dataclasses.replace(base.strategies[p], enabled=True, sizing="fixed", base_lots=BASE_LOTS[p])
                  for p in (A, B)}
    # 第一階段：只算不送，拿淨值與現有票據數來定覆蓋值
    probe_cfg = dataclasses.replace(base, send_enabled=False, strategies=strategies)
    srv, gw = start(probe_cfg, token)
    try:
        print("等 EA 快照…", flush=True)
        wait("收到 EA 快照並完成對賬", lambda: gw.book is not None and gw.reconciled_boot == gw.book["boot"], 120)
        with gw.lock:
            equity = float(gw.book["funds"]["equity"])
            mags = {s.magic for s in strategies.values()}
            mine = [o for o in gw.book["orders"] if o["magic"] in mags]
            others = [o for o in gw.book["orders"] if o["magic"] not in mags]
        if mine:
            stop(srv, gw)
            lock.close()
            sys.exit(f"演練管道名下仍有票據 {[o['ticket'] for o in mine]}：先清掉（fx live drill emit --step 8）再跑")
        pct = round(TARGET_RISK_USD / equity * 100, 6)
        print(f"淨值 {equity}；人手單／孤兒單 {len(others)} 張（不計入額度）；單筆風險% {pct}（≈ {TARGET_RISK_USD} 美元）")
    except Fail as e:
        stop(srv, gw)
        lock.close()
        sys.exit(f"驗收失敗：{e}")
    stop(srv, gw)

    risk = dataclasses.replace(base.risk, max_positions=2, per_trade_risk_pct=min(pct, base.risk.max_open_risk_pct))
    cfg = dataclasses.replace(base, send_enabled=True, strategies=strategies, risk=risk)
    srv, gw = start(cfg, token)
    alive = True                                          # 第 4 步重啟失敗 ⟹ 舊網關已停：清倉要另起一個
    run = Run(gw, cfg)
    rc = 1
    try:
        print("1. 預檢", flush=True)
        wait("對賬完成且可送", lambda: gw.book is not None and gw.reconciled_boot == gw.book["boot"]
             and not gw.send_gates(), 120)
        run.check("可送（帳戶白名單、模擬帳戶、對沖規則、對賬）", True)
        run.check("演練管道名下沒有票據", not run.tickets(A) and not run.tickets(B))

        # ── 2. 掛單成交重錨 ──
        print("2. 掛單成交重錨（a：買入停損，止損／止盈相對成交價）", flush=True)
        bid, ask = run.quote()
        price = round(ask + 2 * PIP, 5)
        emit(cfg, A, [], [pend_leg(price)])
        wait("掛單掛出", lambda: run.leg(A, PEND) is not None and run.idle() and len(run.tickets(A)) == 1, 60)
        print(f"    掛單價 {price}（ask {ask}）", flush=True)
        order_px = {"v": price}

        def move_pend():
            _b, a = run.quote()
            new = round(a + 0.5 * PIP, 5)
            print(f"    {PEND_MOVE_AFTER // 60} 分鐘未成交：重發新版，掛單價 {order_px['v']} → {new}（現價 ask {a}）", flush=True)
            order_px["v"] = new
            emit(cfg, A, [], [pend_leg(new)])

        run.wait_with_move("買入停損成交",
                           lambda: (run.leg(A, PEND) or {}).get("kind") == "position" and run.idle(),
                           PEND_MOVE_AFTER, PEND_TIMEOUT, move_pend)
        leg = run.leg(A, PEND)
        fill = float(leg["price"])
        print(f"    成交價 {fill}", flush=True)
        # 成交後目標照舊（掛單 leg 仍列在 pending）⟹ 網關重錨；等止損止盈到位
        wait("止損止盈重錨到位", lambda: (lambda o: o is not None and abs(o["sl"] - (fill - SL_PIPS * PIP)) <= TOL
                                          and abs(o["tp"] - (fill + TP_PIPS * PIP)) <= TOL)(run.order(leg["ticket"]))
             and run.idle(), 90)
        o = run.order(leg["ticket"])
        run.check("券商止損 = 成交價 − 20 點、止盈 = 成交價 + 40 點（誤差 0.1 點）",
                  abs(o["sl"] - (fill - SL_PIPS * PIP)) <= TOL and abs(o["tp"] - (fill + TP_PIPS * PIP)) <= TOL,
                  f"成交 {fill}、止損 {o['sl']}、止盈 {o['tp']}")
        fills = run.events("fill", A, PEND)
        run.check("帳本有 fill 事件", bool(fills))
        op = fills[-1]["data"].get("order_price", order_px["v"])
        re = [e for e in run.events("command", A, PEND) if e["data"]["action"] == "reanchor"]
        if abs(fill - op) >= 5e-6:
            run.check("成交價 ≠ 掛單價 ⟹ 有 reanchor 指令", bool(re), f"掛單價 {op}、成交價 {fill}")
        else:
            run.check("成交價 = 掛單價 ⟹ 不需要重錨", True)
        run.check("沒有重複票據", len(run.tickets(A)) == 1 and run.n_commands(A, PEND) == 1,
                  f"票據 {len(run.tickets(A))}、開／掛單指令 {run.n_commands(A, PEND)}")
        emit(cfg, A, [])                                   # 收掉，免得和 b 同向兩邊佔倉
        wait("a 平倉", lambda: not run.tickets(A) and run.idle(), 90)

        # ── 3. 兩段分批止盈 ──
        print("3. 兩段分批止盈（b：x0 自己的止盈、r 不設止盈）", flush=True)
        bid, ask = run.quote()
        emit(cfg, B, tranche_legs(ask, X0_TP_PIPS))
        wait("兩段開出", lambda: run.leg(B, X0) is not None and run.leg(B, R) is not None
             and len(run.tickets(B)) == 2 and run.idle(), 90)
        lx, lr = run.leg(B, X0), run.leg(B, R)
        fx, fr = float(lx["price"]), float(lr["price"])

        def tranche_ok():
            ox, orr = run.order(lx["ticket"]), run.order(lr["ticket"])
            return (ox is not None and orr is not None
                    and abs(ox["sl"] - (fx - SL_PIPS * PIP)) <= TOL and abs(orr["sl"] - (fr - SL_PIPS * PIP)) <= TOL
                    and abs(ox["tp"] - (fx + X0_TP_PIPS * PIP)) <= TOL and orr["tp"] == 0)
        try:
            wait("兩段止損止盈到位", lambda: tranche_ok() and run.idle(), 90)
        except Fail:
            if run.order(lx["ticket"]) is not None:       # x0 已經成交止盈就不必驗這一項
                raise
        ox, orr = run.order(lx["ticket"]), run.order(lr["ticket"])
        run.check("兩段各 0.01 手、r 沒有止盈",
                  orr is not None and orr["lots"] == 0.01 and orr["tp"] == 0 and (ox is None or ox["lots"] == 0.01),
                  f"x0 成交 {fx}、r 成交 {fr}")
        run.check("同一個 group", lx.get("group") == lr.get("group") == GRP, str(lx.get("group")))
        # r 開倉後網關會按實際成交價重錨止損（可能只差 0.1 點）：等重錨落定再記「原始值」
        wait("r 止損已按成交價重錨",
                 lambda: (o := run.order(lr["ticket"])) is not None and abs(o["sl"] - (fr - SL_PIPS * PIP)) <= 0.1 * PIP + 1e-9,
                 timeout=60)
        orr = run.order(lr["ticket"])
        r_before = (lr["ticket"], round(orr["sl"], 5), orr["tp"])
        x0_state = {"tp_pips": X0_TP_PIPS}

        def move_x0():
            b, _a = run.quote()
            new_tp = round(b + 1 * PIP, 5)
            o = run.order(lx["ticket"])
            if o is None or (o["tp"] and new_tp >= o["tp"]):
                print(f"    10 分鐘未到止盈，但 bid + 1 點 = {new_tp} 不比現有止盈 {o and o['tp']} 更近：不改，繼續等", flush=True)
                return
            print(f"    10 分鐘未到止盈：x0 止盈改到 bid {b} + 1 點 = {new_tp}（絕對價；距成交價 "
                  f"{round((new_tp - fx) / PIP, 2)} 點；改單）", flush=True)
            emit(cfg, B, tranche_legs(ask, x0_state["tp_pips"], x0_abs_tp=new_tp))

        run.wait_with_move("x0 觸及止盈平倉",
                           lambda: run.order(lx["ticket"]) is None and run.retired(B, X0),
                           X0_MOVE_AFTER, X0_TIMEOUT, move_x0)
        h = run.closed(lx["ticket"])
        tp_hit = h is not None and (abs(h["close_price"] - (fx + x0_state["tp_pips"] * PIP)) <= PIP
                                    or "tp" in (h["comment"] or ""))
        run.check("x0 在自己的止盈平倉", tp_hit,
                  f"平倉價 {h and h['close_price']}、註釋 {h and h['comment']!r}、止盈 {round(fx + x0_state['tp_pips'] * PIP, 5)}")
        run.check("x0 已退役", run.retired(B, X0))
        for i in (1, 2):                                   # 再過兩輪目標：不重開
            emit(cfg, B, tranche_legs(ask, x0_state["tp_pips"]))
            time.sleep(8)
            wait(f"第 {i} 輪目標處理完", run.idle, 60)
        run.check("x0 兩輪後仍不重開", run.n_commands(B, X0) == 1 and run.leg(B, X0) is None
                  and len([o for o in run.tickets(B) if o["ticket"] != lr["ticket"]]) == 0,
                  f"開倉指令 {run.n_commands(B, X0)} 次")
        orr = run.order(lr["ticket"])
        run.check("r 仍在、止損止盈沒動", orr is not None and (orr["ticket"], round(orr["sl"], 5), orr["tp"]) == r_before,
                  f"{r_before} → {orr and (orr['ticket'], round(orr['sl'], 5), orr['tp'])}")
        run.check("r 沒有被改單或平倉",
                  not [e for e in run.events("command", B, R) if e["data"]["action"] in ("modify", "close")])

        def closed_ev():
            return [e["data"] for e in run.events("trade_closed", B) if e["data"]["ticket"] == lx["ticket"]]
        wait("x0 的 trade_closed 入帳", closed_ev, 90)
        grp = closed_ev()[0].get("group")
        run.check("trade_closed 帶 group", bool(grp) and str(grp).endswith("/" + GRP), str(grp))

        # ── 4. 重啟冪等 ──
        print("4. 重啟冪等", flush=True)
        tickets_before = sorted(o["ticket"] for o in run.tickets_all())
        n_cmd = run.n_commands_all()
        stop(srv, gw)
        alive = False
        srv, gw = start(cfg, token)
        alive = True
        run.gw = gw
        wait("重啟後對賬完成", lambda: gw.book is not None and gw.reconciled_boot == gw.book["boot"]
             and not gw.send_gates(), 120)
        emit(cfg, B, tranche_legs(ask, x0_state["tp_pips"]))     # 同一份目標、新 seq
        time.sleep(10)
        wait("重發後處理完", run.idle, 60)
        run.check("重啟＋重發同一份目標：沒有新單、沒有改單",
                  sorted(o["ticket"] for o in run.tickets_all()) == tickets_before and run.n_commands_all() == n_cmd,
                  f"票據 {tickets_before}、指令數 {n_cmd}→{run.n_commands_all()}")
        rc = 0
    except Fail as e:
        print(f"驗收失敗：{e}", flush=True)
    except KeyboardInterrupt:
        print("中斷：清倉後退出", flush=True)
    except Exception as e:                                # 例如第 4 步重啟時端口未釋放：照樣清倉
        print(f"驗收出錯：{type(e).__name__}：{e}", flush=True)
    finally:
        print("5. 清倉", flush=True)
        if not alive:
            try:                                          # 舊網關已停、新的沒起來：用一個新的網關清倉，不空等死網關
                srv, gw = start(cfg, token)
                alive = True
                run.gw = gw
                wait("清倉用的網關對賬完成", lambda: gw.book is not None and gw.reconciled_boot == gw.book["boot"]
                     and not gw.send_gates(), 120)
            except (Fail, OSError, KeyboardInterrupt) as e:
                print(f"  ✗ 起不了清倉用的網關（{e}）", flush=True)
        try:
            if not alive:
                raise Fail("沒有在運行的網關")
            emit(cfg, A, [])
            emit(cfg, B, [])
            wait("演練管道全部平掉", lambda: not run.tickets(A) and not run.tickets(B) and run.idle(), 180)
            print("  ✓ 已清倉", flush=True)
        except Fail as e:
            rc = 1
            print(f"  ✗ 清倉未完成（{e}）：請在選單列啟動 order-gateway 後執行 fx live drill emit --step 8", flush=True)
        except KeyboardInterrupt:
            rc = 1
            print("  ✗ 清倉被中斷：請在選單列啟動 order-gateway 後執行 fx live drill emit --step 8", flush=True)
        if alive:
            stop(srv, gw, final=True)
        lock.close()
    res = replay_decisions(cfg.directory / JOURNAL_FILE)
    print(f"帳本重算：風控決定 {res['decisions']} 筆、擋下 {res['refused']} 筆、不一致 {len(res['mismatches'])} 筆")
    if not res["ok"]:
        rc = 1
    print("P5 驗收" + ("通過" if rc == 0 else "未通過") + "。記得在選單列重新啟動 order-gateway。")
    return rc


if __name__ == "__main__":
    sys.exit(main())
