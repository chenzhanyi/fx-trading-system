#!/usr/bin/env python3
"""E4 §13.3：在辦公室工作站網關上重跑 P5 驗收（掛單成交重錨、兩段分批止盈、重啟冪等、清倉＋帳本重算）。

舊的 scripts/p5_demo_acceptance.py 是在 Mac 本進程起網關跑的；E4 之後網關在工作站執行器裡，所以改成：
  - 走**正式策略包管道**：以工作站目前生效的版本為底，加兩條「演練條目」（drill- 管道，mode exec，專用 magic
    20263901／20263902，sizing fixed：a 0.01 手、b 0.02 手分兩段各 0.01），特批簽名後推上去；eur-ma／eur-cz1 等
    非演練條目、風控數值原樣沿用（Desk.drill_package 只許換演練條目）。
  - 演練條目沒有影子帳本，目標單只來自**總台簽名的 drill_book 控制單**（包管理器核驗簽名、防重放、條目已生效，
    再照包內 strategy_id 組成目標單寫進 live_targets）；網關照包的路由與風控照常執行——沒有另開送單路徑。
  - 觀測走 SSH 跑工作站的唯讀指令 ``python -m fx.edge drill-status``（scripts/deploy_edge.remote_ps）。
  - 重啟冪等：``deploy_edge`` 的 hold → 執行器退出 → release → FxExec 看門狗重新拉起（同一本帳）。
    hold 期間整個執行器停（約 10–30 秒）：eur-ma／eur-cz1 的倉位只靠券商端止損止盈，影子行情事後補上。
  - 結束（成功、失敗、Ctrl-C 都一樣）：先對兩條演練管道各送一份空目標（清倉），再推一版移除演練條目的包
    （進退役；工作站在退役時若最後一份目標不是空的會自動補空目標，再記退役完畢）。

只碰演練 magic；人手單、TrendJudgeEA3、eur-ma／eur-cz1 的票據網關本來就不動。

驗收步驟（失敗即清倉退役。唯獨第 3 步行情未觸及時接著驗第 4、5 步，整體未完整，回 3）：
  0. 預檢：執行器在跑、網關開著且總開關開、MT4 當下登入的是模擬帳戶（真倉一律中止）、可送、沒有待生效的包、
     總台記錄的生效版本 = 工作站的、演練 magic 名下沒有票據、持倉上限還留得出 2 個位子。
  1. 推演練包 v(N+1)；等兩條演練條目生效、網關重建後就緒。
  2. 掛單成交重錨：a 掛買入停損（ask + 2 點），止損 20／止盈 40 點相對成交價；5 分鐘沒成交 ⟹ 掛單價挪到 ask + 0.5
     點；最多 15 分鐘。驗券商止損止盈 = 成交價 −20／+40 點（0.1 點）、fill 事件、成交價≠掛單價時有 reanchor 指令、
     沒有重複票據；然後 a 收掉。
  3. 兩段分批止盈：b 市價開 x0（止盈成交價 + 3 點）與 r（不設止盈）各 0.01；10 分鐘沒到 ⟹ x0 止盈改到 bid + 1 點
     （之後每 3 分鐘再往現價收，只收近、不放遠）；
     最多 20 分鐘。驗 x0 在自己的止盈平倉並退役、之後兩輪目標都不重開、r 不動、trade_closed 帶同一個 group。
  4. 重啟冪等：hold／release 重啟執行器，重發同一份目標（新控制單、新 seq）⟹ 演練名下沒有新單、沒有改單。
  5. 清倉 ＋ 推移除包 v(N+2)（演練條目進退役 → 退役完畢）＋ 工作站帳本重算全部風控決定 ⟹ 不一致 0 筆。

用法（Mac；先 ``scripts/deploy_edge.py --host windows-office push`` 把本版程式送上工作站並讓執行器重啟一次）：
  .venv/bin/python scripts/p5_edge_acceptance.py --plan              # 只連線讀狀態、印計劃，不推包不下單
  .venv/bin/python scripts/p5_edge_acceptance.py --login 52158008    # 真的跑（行情不動時最長約 60 分鐘）
  .venv/bin/python scripts/p5_edge_acceptance.py --steps 3          # 只補第 3 步，仍做預檢、建包及清倉退役
  .venv/bin/python scripts/p5_edge_acceptance.py --cleanup           # 中斷後補做第 5 步（清倉＋退役演練條目）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from fx.edge import package as pk  # noqa: E402
from fx.edge.drill_status import PIPE_RE  # noqa: E402
from fx.live import drill  # noqa: E402
from p5_transport import Disconnected, Fail, TimedRemote, Window  # noqa: E402

HOST = "windows-office"
A, B = "drill-p5-a", "drill-p5-b"
PIPES = (A, B)
CODES = {A: "drill_p5_a", B: "drill_p5_b"}
MAGICS = {A: 20263901, B: 20263902}
LOTS = {A: 0.01, B: 0.02}               # b 的兩段各 0.5 ⟹ 各 0.01
NOTE = ("E4 §13.3 驗收演練（P5 重跑：掛單成交重錨、兩段分批止盈、重啟冪等、清倉）；只碰演練 magic "
        f"{MAGICS[A]}/{MAGICS[B]}，0.01 手；結束即清倉並退役")
NOTE_END = "E4 §13.3 驗收演練結束：移除演練條目（進退役，工作站自動清倉）"
PIP = 0.0001
TOL = 1.0e-5 + 1e-9                     # 0.1 點
SL_PIPS, TP_PIPS, X0_TP_PIPS = 20, 40, 3
PEND_MOVE_AFTER, PEND_TIMEOUT = 300, 900
X0_MOVE_AFTER, X0_MOVE_EVERY, X0_TIMEOUT = 600, 180, 1200   # 第一次改單後每 3 分鐘再往現價收（靜市也能觸及）
VALID_S = 3600
POLL_S = 3.0
FRESH_S = 30.0                          # 執行器狀態檔的 now 與本機鐘相差超過它 ⟹ 視為沒在跑


CLEANUP = ".venv/bin/python scripts/p5_edge_acceptance.py --cleanup"


def _h(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def drill_entry(pipe: str) -> dict:
    code = CODES[pipe]
    return {"strategy_id": f"{code}:v1", "strategy": code, "version": 1, "pipeline": pipe,
            "code_sha256": _h(f"{code}:v1:code"), "sheet_sha256": _h(f"{code}:v1:sheet"), "symbol": "EURUSD",
            "timeframe": "M1", "magic": MAGICS[pipe], "sizing": "fixed", "base_lots": LOTS[pipe],
            "max_lots": LOTS[pipe], "priority": 900, "max_drawdown_pct": None, "mode": "exec",
            "eligibility": {k: False for k in pk.ELIGIBILITY_KEYS}, "special": NOTE}


def _iso_to_ts(value) -> float | None:
    try:
        t = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.timestamp()


# ── 遠端（真的辦公室）────────────────────────────────────
class RemoteOps:
    """總台 → 工作站：唯讀觀測、hold／release（deploy_edge 的現成函式）。"""

    def __init__(self, host):
        self.host = host
        self.deadline = math.inf
        self.remote = None

    monotonic = staticmethod(time.monotonic)

    def remaining(self, limit):
        remaining = self.deadline - self.monotonic()
        if remaining <= 0:
            raise Disconnected("SSH 步驟已達時限")
        return min(limit, remaining)

    def _run(self, script, timeout):
        import deploy_edge as de
        r = de.remote_ps(self.host, script, timeout=self.remaining(timeout), retry=False)
        if r.returncode == 255:
            raise ConnectionError("SSH 連線中斷")
        if r.returncode:
            raise Fail(f"工作站指令失敗（返回碼 {r.returncode}）")
        return r

    def status(self, after_id: int = 0, replay: bool = False) -> dict:
        for p in PIPES:
            assert PIPE_RE.fullmatch(p)
        args = " ".join(f"--pipeline {p}" for p in PIPES) + f" --after-id {int(after_id)}" + \
            (" --replay" if replay else "")
        script = (f"$ErrorActionPreference='Stop'; $root={self.host.powershell_worker_root}; "
                  "Set-Location -LiteralPath $root; "
                  f"& (Join-Path $root 'runtime\\python.exe') -B -m fx.edge drill-status {args}; exit $LASTEXITCODE")
        r = self._run(script, 120)
        lines = [ln for ln in (r.stdout or "").splitlines() if ln.startswith("{")]
        if not lines:
            raise Fail("工作站 drill-status 沒有輸出 JSON")
        return json.loads(lines[-1])

    def _control(self, action):
        import deploy_edge as de
        sub = de.CONTROL[action]
        self._run(f"$ErrorActionPreference='Stop'; $root={self.host.powershell_worker_root}; "
                  "Set-Location -LiteralPath $root; "
                  f"& (Join-Path $root 'runtime\\python.exe') -B -m fx.edge {sub}; exit $LASTEXITCODE", 60)

    def hold(self):
        self._control("hold")

    def release(self):
        self._control("release")

    @staticmethod
    def now() -> float:
        return time.time()

    @staticmethod
    def sleep(s: float):
        time.sleep(s)


# ── 驗收 ─────────────────────────────────────────────────
class WaitExpired(Fail):
    """Local business deadline. SSH failures and invalid evidence never take this path."""


def selected_steps(raw):
    parts = raw.split(",")
    if not parts or any(n not in {"2", "3", "4"} for n in parts) or len(set(parts)) != len(parts):
        raise argparse.ArgumentTypeError("請用逗號列出要補驗的步驟 2、3 或 4，不可重複")
    return frozenset(map(int, parts))


class Acceptance:
    def __init__(self, ops, desk, *, out=print, expect_login: int | None = None, restart: bool = True,
                 tag: str | None = None, outage_timeout=600.0, steps=(2, 3, 4)):
        self.selected = frozenset(steps)
        if not self.selected or not self.selected <= {2, 3, 4}:
            raise ValueError("補驗步驟只可選 2、3、4")
        self.step_results = {n: "尚未執行" if n in self.selected or n in (0, 1, 5) else "未選"
                             for n in range(6)}
        self.current_step = 0
        self.outage_timeout = outage_timeout
        self.ops, self.desk, self.out = ops, desk, out
        self.expect_login = expect_login
        self.expect_server = None
        self.restart = restart
        self.tag = tag or time.strftime("%m%d%H%M", time.gmtime(ops.now()))
        self.pend = "P" + self.tag
        self.grp = "L" + self.tag
        self.x0, self.r = f"{self.grp}:x0", f"{self.grp}:r"
        self.results: list[tuple[str, bool, str]] = []
        self.base_id = 0
        self.st: dict = {}
        self.held = False
        self.started = False
        self.drill_version = None
        self.final_version = None
        self._last_issue: dict[str, float] = {}

    # 觀測
    def window(self):
        return Window(self.ops, self.out, self.outage_timeout)

    def _observe(self, replay=False):
        st = self.ops.status(after_id=self.base_id, replay=replay)
        if not isinstance(st, dict) or not isinstance(st.get("packages"), dict):
            raise Fail("工作站狀態不完整")
        if self.started and not self.held:
            self._verify_account(st)
        self.st = st
        return st

    def _verify_account(self, st):
        account = (st.get("gateway") or {}).get("account") or {}
        login, server = account.get("login"), account.get("server")
        if (account.get("trade_mode") != "demo" or type(login) is not int or login <= 0
                or not isinstance(server, str) or not server.strip()
                or self.expect_login not in (None, login) or self.expect_server not in (None, server)):
            raise Fail("演練帳戶已切換或無法核實，拒絕繼續操作")
        self.expect_login, self.expect_server = login, server

    def poll(self, replay=False, *, window=None) -> dict:
        return (window or self.window()).read(lambda: self._observe(replay))

    def gw(self) -> dict:
        return self.st.get("gateway") or {}

    def strat(self, p) -> dict:
        return (self.gw().get("strategies") or {}).get(p) or {}

    def leg(self, p, lid):
        c = (self.strat(p).get("legs") or {}).get(lid)
        return None if c is None else dict(c)

    def retired(self, p, lid) -> bool:
        return lid in (self.strat(p).get("retired") or [])

    def idle(self) -> bool:
        return all(not self.strat(p).get("active_commands") for p in PIPES)

    def orders(self, p) -> list:
        return [o for o in (self.st.get("book") or {}).get("drill_orders") or [] if o.get("magic") == MAGICS[p]]

    def order(self, ticket):
        return next((o for o in (self.st.get("book") or {}).get("drill_orders") or [] if o["ticket"] == ticket), None)

    def quote(self) -> tuple[float, float]:
        syms = ((self.gw().get("ea") or {}).get("symbols") or {})
        key = "EURUSD" if "EURUSD" in syms else next((k for k in syms if k.upper().startswith("EURUSD")), None)
        if key is None:
            raise Fail("工作站網關沒有 EURUSD 報價")
        return float(syms[key]["bid"]), float(syms[key]["ask"])

    def events(self, kind, p, leg=None) -> list:
        return [e for e in self.st.get("events") or [] if e["kind"] == kind and e["pipeline"] == p
                and (leg is None or (e.get("data") or {}).get("leg_id") == leg)]

    def n_commands(self, p, leg, actions=("open", "pending")) -> int:
        return len([e for e in self.events("command", p, leg) if e["data"].get("action") in actions])

    def n_commands_all(self) -> int:
        return sum(sum(v.values()) for v in (self.st.get("command_counts") or {}).values())

    def executor_fresh(self) -> bool:
        t = _iso_to_ts((self.st.get("executor") or {}).get("now"))
        return t is not None and abs(self.ops.now() - t) <= FRESH_S

    def sendable(self) -> bool:
        g = self.gw()
        return (g.get("mode") == "live" and not g.get("gate_reasons") and (g.get("ready") or {}).get("ready")
                and self.executor_fresh())

    # 動作
    def check(self, name, ok, detail=""):
        self.results.append((name, bool(ok), detail))
        self.out(("  ✓ " if ok else "  ✗ ") + name + (f"：{detail}" if detail else ""))
        if not ok:
            raise Fail(name)

    def wait(self, desc, cond, timeout=90.0, every=POLL_S):
        window = self.window()
        end = window.now() + timeout
        while True:
            self.poll(window=window)
            v = cond()
            if v:
                return v
            if window.now() >= end + window.lost:
                raise WaitExpired(f"逾時：{desc}" + self._hint())
            self.ops.sleep(every)

    def _hint(self) -> str:
        notes = {p: self.strat(p).get("notes") for p in PIPES if self.strat(p).get("notes")}
        g = self.gw()
        bits = []
        if notes:
            bits.append(f"演練條目提示 {notes}")
        if g.get("gate_reasons"):
            bits.append(f"送單閘門 {g['gate_reasons']}")
        return ("（" + "；".join(bits)[:600] + "）") if bits else ""

    def wait_with_move(self, desc, done, move_after, timeout, move, every=POLL_S, repeat=None):
        """到 move_after 秒呼叫 move 一次；給 repeat ⟹ 之後每隔 repeat 秒再呼叫，直到完成或逾時。"""
        window = self.window()
        t0 = window.now()
        next_move, last_log = move_after, t0
        while True:
            self.poll(window=window)
            if done():
                return True
            el = window.now() - t0
            if el >= timeout + window.lost:
                raise WaitExpired(f"逾時：{desc}" + self._hint())
            if next_move is not None and el >= next_move:
                next_move = None if repeat is None else el + repeat
                move()
            if window.now() - last_log >= 60:
                last_log = window.now()
                bid, ask = self.quote()
                self.out(f"    …等待{desc}（已 {int(el)} 秒；bid {bid} ask {ask}）")
            self.ops.sleep(every)

    def _set_hold(self, held):
        # heartbeat 停止是第 4 步的預期行為。只有 run/hold 能確認控制指令。
        def resolve(st):
            actual = st.get("held")
            if type(actual) is not bool:
                raise Fail("無法核實執行器暫停標記，拒絕重送")
            return actual == held

        self.window().write(self.ops.hold if held else self.ops.release, self._observe, resolve)

    def _not_delivered(self, window, packages, stem):
        """回傳 False 只表示有證據可重送。None 表示可能在途，繼續觀察。"""
        ready = packages.get("inbox_ready")
        if not isinstance(ready, list) or stem in ready:
            return None
        remote = getattr(self.ops, "remote", None)
        if remote is not None and not window.read(remote.withdrawn):
            return None
        return False

    def _receipt(self, version, sha, prev):
        # Desk.push 只有在 .ready 成功回覆後才寫出這筆紀錄。補齊才能用正確底版退役。
        from fx.live.package_cmd import _append_jsonl
        if not any(r.get("version") == version and r.get("package_sha256") == sha
                   for r in self.desk.pushes() if r.get("kind") == "package"):
            _append_jsonl(self.desk.dir / "pushes.jsonl", {
                "at": self.desk.ctx.clock(), "kind": "package", "workstation": self.desk.ws,
                "version": version, "prev_version": prev, "package_sha256": sha})

    def _reconcile_cleanup(self):
        # --cleanup 可能是新進程。只認本機特批的演練包／移除包，並核對工作站生效內容。
        packages = self.st["packages"]
        version, sha = packages["active_version"], packages.get("active_package_sha256")
        if self.desk.expected_active() == version:
            return
        if not sha or not any(r.get("version") == version and r.get("package_sha256") == sha
                              and r.get("note") in (NOTE, NOTE_END) and r.get("workstation") == self.desk.ws
                              for r in self.desk.approvals()):
            raise Fail("工作站生效版本與總台紀錄不符，無法確認演練包的底版")
        data, _ = self.desk.package_bytes(version)
        if pk.package_sha256(data) != sha:
            raise Fail("工作站生效包與本機內容不符，拒絕推移除包")
        self._receipt(version, sha, self.desk.manifest(version)["prev_version"])
        if self.desk.expected_active() != version:
            raise Fail("總台仍無法核實演練包底版，拒絕推移除包")

    def _package(self, entries, note):
        result = self.desk.drill_package(entries, note=note, push=False)
        version, sha = result["version"], result["package_sha256"]
        window = self.window()

        def resolve(st):
            packages = st["packages"]
            staged = packages.get("staged") or {}
            if packages.get("active_version") == version or staged.get("version") == version:
                remote_sha = (packages.get("active_package_sha256") if packages.get("active_version") == version
                              else staged.get("package_sha256"))
                if remote_sha != sha:
                    raise Fail(f"工作站 v{version} 的內容無法核對，拒絕重推")
                self._receipt(version, sha, result["prev_version"])
                return True
            if any(e.get("event") == "rejected" and e.get("version") == version
                   for e in packages.get("recent_events") or []):
                raise Fail(f"工作站已拒收 v{version}，不自動重推")
            if (packages.get("active_version") != result["prev_version"] or staged
                    or (packages.get("seen_max") or 0) >= version):
                raise Fail(f"工作站版本已改變，無法安全重送 v{version}")
            return self._not_delivered(window, packages, f"pkg-{version}")

        window.write(lambda: self.desk.push(version), self._observe, resolve)
        return result

    def issue(self, p, positions, pending=()):
        """簽名與上傳分開，以確切的檔名、簽發時間及雜湊辨別已受理的控制單。"""
        from fx.live.package_cmd import INBOX_REMOTE, _append_jsonl
        window = self.window()
        res = {}
        sha = None

        def send():
            nonlocal res, sha
            gap = self.ops.now() - self._last_issue.get(p, -1e9)
            if gap < 1.2:
                self.ops.sleep(1.2 - gap)
            res, sha = {}, None
            res = self.desk.drill_book(p, list(positions), list(pending), valid_s=VALID_S, push=False)
            self._last_issue[p] = self.ops.now()
            stem = res["name"]
            files = [(self.desk.dir / f"{stem}.{ext}", f"{INBOX_REMOTE}/{stem}.{ext}") for ext in ("json", "sig")]
            sha = hashlib.sha256(files[0][0].read_bytes()).hexdigest()
            self.desk._upload(self.desk._remote(), files, f"{INBOX_REMOTE}/{stem}.ready")
            return True

        def seen():
            packages = self.st["packages"]
            state = (packages.get("drill") or {}).get(p) or {}
            issued = res["issued_at"]
            if state.get("issued_at") == issued:
                if state.get("file") != res["name"] or state.get("control_sha256") != sha:
                    raise Fail(f"{p} 同時刻控制單與本次簽發內容不符")
                return True
            rejection = state.get("rejected") or {}
            if rejection.get("file") == res["name"] or rejection.get("issued_at") == issued:
                raise Fail(f"工作站拒收 {p} 的演練目標：{rejection.get('reasons')}")
            if state.get("issued_at") and pk.parse_utc(state["issued_at"]) > pk.parse_utc(issued):
                raise Fail(f"{p} 已有更新的控制單，拒絕覆蓋")
            return False

        def resolve(st):
            if not res or sha is None:
                raise Fail("本機簽發控制單未完成，拒絕自動重送")
            if seen():
                return True
            packages = st["packages"]
            if ((packages.get("entry_state") or {}).get(p) or {}).get("role") != "active":
                raise Fail(f"{p} 已不在生效中，拒絕重送")
            return self._not_delivered(window, packages, res["name"])

        window.write(send, self._observe, resolve)
        _append_jsonl(self.desk.dir / "pushes.jsonl", {"at": self.desk.ctx.clock(), "kind": "drill_book",
                      "name": res["name"], "pipeline": p, "workstation": self.desk.ws})
        res["pushed"] = True
        self.wait(f"工作站受理 {p} 的演練目標", seen, timeout=60, every=2.0)
        return res

    # 目標內容
    def pend_leg(self, price):
        return drill._pend(self.pend, "long", "stop", price, price - SL_PIPS * PIP, price + TP_PIPS * PIP,
                           anchor=drill._anchor(SL_PIPS, TP_PIPS))

    def tranche_legs(self, ref, x0_pips, x0_abs_tp=None):
        if x0_abs_tp is None:
            x0 = drill._pos(self.x0, "long", ref - SL_PIPS * PIP, ref + x0_pips * PIP,
                            anchor=drill._anchor(SL_PIPS, x0_pips),
                            tranche={"group": self.grp, "fraction": 0.5, "index": 0})
        else:
            x0 = drill._pos(self.x0, "long", ref - SL_PIPS * PIP, x0_abs_tp, anchor=drill._anchor(SL_PIPS, None),
                            tranche={"group": self.grp, "fraction": 0.5, "index": 0})
        r = drill._pos(self.r, "long", ref - SL_PIPS * PIP, None, anchor=drill._anchor(SL_PIPS, None),
                       tranche={"group": self.grp, "fraction": 0.5, "index": None})
        return [x0, r]

    # ── 0. 預檢 ──
    def preflight(self, *, for_plan=False) -> dict:
        from fx.live.risk_gate import parse_risk
        st = self.poll()
        info = {}
        g = st.get("gateway") or {}
        acc = g.get("account") or {}
        pkgs = st.get("packages") or {}
        info["executor"] = st.get("executor")
        info["account"] = acc
        info["active_version"] = pkgs.get("active_version")
        info["expected_version"] = self.desk.expected_active()
        info["staged"] = pkgs.get("staged")
        info["send"] = {"mode": g.get("mode"), "gate_reasons": g.get("gate_reasons"), "ready": g.get("ready")}
        book = st.get("book") or {}
        info["orders"] = {"drill": len(book.get("drill_orders") or []), "system": book.get("system_orders"),
                          "other": book.get("other_orders")}
        risk = parse_risk(self.desk.manifest(info["expected_version"])["risk"]) if info["expected_version"] else None
        info["max_positions"] = None if risk is None else risk.max_positions
        problems = []
        if not isinstance(pkgs.get("inbox_ready"), list) or type(st.get("held")) is not bool:
            problems.append("需要可核對收件與暫停標記的新版 drill-status")
        if st.get("held") or pkgs.get("inbox_ready"):
            problems.append("工作站有暫停標記或尚未處理的演練收件")
        if not self.executor_fresh():
            problems.append("工作站執行器沒在跑（狀態檔不新鮮）")
        if not st.get("gateway_enabled") or not (st.get("gateway_summary") or {}).get("send_enabled"):
            problems.append("工作站網關沒開或總開關關著（edge.gateway.send_enabled）")
        if acc.get("trade_mode") != "demo":
            problems.append(f"MT4 當下登入的不是模擬帳戶（{acc.get('trade_mode')}，帳號 {acc.get('login')}）：一律中止")
        if self.expect_login is not None and acc.get("login") != self.expect_login:
            problems.append(f"MT4 當下登入帳號 {acc.get('login')} 不是指定的 {self.expect_login}")
        if (type(acc.get("login")) is not int or acc["login"] <= 0
                or not isinstance(acc.get("server"), str) or not acc["server"].strip()):
            problems.append("無法核實模擬帳號與伺服器")
        if pkgs.get("staged"):
            problems.append(f"工作站還有待生效的 v{pkgs['staged'].get('version')}，等它生效後再跑")
        if not info["expected_version"] or pkgs.get("active_version") != info["expected_version"]:
            problems.append(f"總台記錄應生效 v{info['expected_version']}，工作站回報 v{pkgs.get('active_version')}")
        active_drill = [p for p, es in (pkgs.get("entry_state") or {}).items()
                        if es and es.get("role") == "active"]
        if active_drill:
            problems.append(f"演練條目 {active_drill} 仍在生效中（上次沒收尾？先跑 --cleanup）")
        if book.get("drill_orders"):
            problems.append(f"演練 magic 名下仍有票據 {[o['ticket'] for o in book['drill_orders']]}（先跑 --cleanup）")
        if risk is not None and isinstance(book.get("system_orders"), int) \
                and risk.max_positions - book["system_orders"] < 2:
            problems.append(f"系統票據 {book['system_orders']} 張，持倉上限 {risk.max_positions}：留不出演練要的 2 個位子")
        if not for_plan and not self.sendable():
            problems.append(f"網關此刻不可送：{g.get('gate_reasons') or (g.get('ready') or {}).get('note')}")
        info["problems"] = problems
        return info

    def run(self) -> int:
        rc = 1
        try:
            self.out("0. 預檢")
            try:                                                  # 剛重建／剛換登的網關要幾份快照才就緒
                self.wait("網關可送", self.sendable, timeout=120, every=5.0)
            except Disconnected:
                raise
            except Fail:
                pass
            info = self.preflight()
            if info["problems"]:
                for p in info["problems"]:
                    self.out(f"  ✗ {p}")
                self.out("預檢未過：沒有推包、沒有下單。")
                self.step_results[0] = "失敗"
                return 2
            self.out(f"  ✓ 帳號 {info['account'].get('login')}（{info['account'].get('server')}，模擬帳戶）；生效 "
                     f"v{info['active_version']}；系統票據 {info['orders']['system']}、他人票據 {info['orders']['other']}")
            self._verify_account(self.st)
            self.step_results[0] = "通過"
            self.steps()
            rc = 0 if all(self.step_results[n] == "通過" for n in self.selected) else 3
        except Fail as e:
            self.out(f"驗收失敗：{e}")
        except KeyboardInterrupt:
            self.out("中斷：清倉並退役演練條目後退出")
        except Exception as e:  # noqa: BLE001 - 任何意外照樣清倉
            self.out(f"驗收出錯：{type(e).__name__}：{e}")
        finally:
            if rc == 1:
                self.step_results[self.current_step] = "失敗"
            if self.started or self.held:
                self.step_results[5] = "失敗"
                try:
                    if self.cleanup():
                        self.step_results[5] = "通過"
                    else:
                        rc = 1
                except (Exception, KeyboardInterrupt) as exc:
                    self.out(f"收尾尚未核實（{type(exc).__name__}），請執行 {CLEANUP}")
                    rc = 1
            self.out("分步結果 " + json.dumps(self.step_results, ensure_ascii=False))
        label = "驗收" if self.selected == {2, 3, 4} else "補驗所選步驟"
        self.out("E4 P5 " + label + {0: "通過", 1: "未通過", 3: "未完整"}[rc] + "。")
        return rc

    def steps(self):
        self.current_step = 1
        # ── 1. 推演練包 ──
        self.out("1. 推演練包（以目前生效版為底，只加兩條演練條目）")
        self.started = True
        binding = {"server": self.expect_server, "logins": [self.expect_login]}
        res = self._package([{**drill_entry(p), "account_binding": binding} for p in PIPES], NOTE)
        self.drill_version = res["version"]
        self.out(f"    已推 v{res['version']}（prev v{res['prev_version']}，sha256 {res['package_sha256'][:12]}…）")

        def drill_live():
            es = self.st["packages"].get("entry_state") or {}
            rej = [e for e in self.st["packages"].get("recent_events") or []
                   if e.get("event") == "rejected" and e.get("version") == self.drill_version]
            if rej:
                raise Fail(f"工作站拒收演練包：{rej[-1].get('reasons')}")
            return (all((es.get(p) or {}).get("role") == "active" for p in PIPES)
                    and all(self.strat(p).get("mode") == "live" for p in PIPES) and self.sendable())
        self.wait("演練條目生效且網關就緒", drill_live, timeout=300, every=5.0)
        self.base_id = int(self.st.get("last_id") or 0)
        self.check("演練條目已生效、網關可送", True, f"帳本事件從 id {self.base_id} 之後算")
        self.check("演練 magic 名下沒有票據", not self.orders(A) and not self.orders(B))

        self.step_results[1] = "通過"
        if 2 in self.selected:
            self.current_step = 2
            self._pending_check()
            self.step_results[2] = "通過"
        if self.selected & {3, 4}:
            self.current_step = 3 if 3 in self.selected else 4
            ask, tp = self._tranches()
            if 4 in self.selected:
                self.current_step = 4
                self._restart_check(ask, tp)
                self.step_results[4] = "通過" if self.restart else "只驗重發"

    def _pending_check(self):
        # ── 2. 掛單成交重錨 ──
        self.out("2. 掛單成交重錨（a：買入停損，止損／止盈相對成交價）")
        bid, ask = self.quote()
        price = round(ask + 2 * PIP, 5)
        self.issue(A, [], [self.pend_leg(price)])
        self.wait("掛單掛出", lambda: self.leg(A, self.pend) is not None and self.idle() and len(self.orders(A)) == 1,
                  timeout=120)
        self.out(f"    掛單價 {price}（ask {ask}）")
        order_px = {"v": price}

        def move_pend():
            _b, a = self.quote()
            new = round(a + 0.5 * PIP, 5)
            self.out(f"    {PEND_MOVE_AFTER // 60} 分鐘未成交：重發新版，掛單價 {order_px['v']} → {new}（現價 ask {a}）")
            order_px["v"] = new
            self.issue(A, [], [self.pend_leg(new)])

        self.wait_with_move("買入停損成交",
                            lambda: (self.leg(A, self.pend) or {}).get("kind") == "position" and self.idle(),
                            PEND_MOVE_AFTER, PEND_TIMEOUT, move_pend)
        leg = self.leg(A, self.pend)
        fill = float(leg["price"])
        self.out(f"    成交價 {fill}")

        def reanchored():
            o = self.order(leg["ticket"])
            return (o is not None and abs(o["sl"] - (fill - SL_PIPS * PIP)) <= TOL
                    and abs(o["tp"] - (fill + TP_PIPS * PIP)) <= TOL and self.idle())
        self.wait("止損止盈重錨到位", reanchored, timeout=120)
        o = self.order(leg["ticket"])
        self.check("券商止損 = 成交價 − 20 點、止盈 = 成交價 + 40 點（誤差 0.1 點）",
                   abs(o["sl"] - (fill - SL_PIPS * PIP)) <= TOL and abs(o["tp"] - (fill + TP_PIPS * PIP)) <= TOL,
                   f"成交 {fill}、止損 {o['sl']}、止盈 {o['tp']}")
        fills = self.events("fill", A, self.pend)
        self.check("帳本有 fill 事件", bool(fills))
        op = fills[-1]["data"].get("order_price", order_px["v"])
        re = [e for e in self.events("command", A, self.pend) if e["data"].get("action") == "reanchor"]
        if abs(fill - op) >= 5e-6:
            self.check("成交價 ≠ 掛單價 ⟹ 有 reanchor 指令", bool(re), f"掛單價 {op}、成交價 {fill}")
        else:
            self.check("成交價 = 掛單價 ⟹ 不需要重錨", True)
        self.check("沒有重複票據", len(self.orders(A)) == 1 and self.n_commands(A, self.pend) == 1,
                   f"票據 {len(self.orders(A))}、開／掛單指令 {self.n_commands(A, self.pend)}")
        self.issue(A, [])
        self.wait("a 平倉", lambda: not self.orders(A) and self.idle(), timeout=120)

    def _tranches(self):
        # ── 3. 兩段分批止盈 ──
        self.out(("3. 兩段分批止盈" if 3 in self.selected else "第 4 步準備兩段持倉，不驗止盈")
                 + "（b：x0 自己的止盈、r 不設止盈）")
        bid, ask = self.quote()
        self.issue(B, self.tranche_legs(ask, X0_TP_PIPS))
        self.wait("兩段開出", lambda: self.leg(B, self.x0) is not None and self.leg(B, self.r) is not None
                  and self.idle(), timeout=120)
        lx, lr = self.leg(B, self.x0), self.leg(B, self.r)
        fx, fr = float(lx["price"]), float(lr["price"])

        def tranche_ok():
            ox, orr = self.order(lx["ticket"]), self.order(lr["ticket"])
            if orr is None or abs(orr["sl"] - (fr - SL_PIPS * PIP)) > TOL or orr["tp"] != 0:
                return False
            if ox is None:
                return self.retired(B, self.x0)                  # x0 已在止盈出場
            return abs(ox["sl"] - (fx - SL_PIPS * PIP)) <= TOL and abs(ox["tp"] - (fx + X0_TP_PIPS * PIP)) <= TOL
        self.wait("兩段止損止盈到位", lambda: tranche_ok() and self.idle(), timeout=120)
        ox, orr = self.order(lx["ticket"]), self.order(lr["ticket"])
        self.check("兩段各 0.01 手、r 沒有止盈",
                   orr is not None and abs(orr["lots"] - 0.01) < 1e-9 and orr["tp"] == 0
                   and (ox is None or abs(ox["lots"] - 0.01) < 1e-9), f"x0 成交 {fx}、r 成交 {fr}")
        self.check("同一個 group", lx.get("group") == lr.get("group") == self.grp, str(lx.get("group")))
        # r 開倉後網關按實際成交價重錨止損（可能只差 0.1 點）：等它落定再記「原始值」
        try:
            self.wait("r 止損已按成交價重錨", lambda: (o := self.order(lr["ticket"])) is not None
                      and abs(o["sl"] - round(fr - SL_PIPS * PIP, 5)) < 5e-6 and self.idle(), timeout=60)
        except WaitExpired:
            pass
        orr = self.order(lr["ticket"])
        r_before = (lr["ticket"], round(orr["sl"], 5), orr["tp"])
        x0_tp = {"v": round(fx + X0_TP_PIPS * PIP, 5), "abs": None}

        def move_x0():
            b, _a = self.quote()
            new_tp = round(b + 1 * PIP, 5)
            o = self.order(lx["ticket"])
            if o is None or (o["tp"] and new_tp >= o["tp"]):
                self.out(f"    仍未到止盈，但 bid + 1 點 = {new_tp} 不比現有止盈更近：不改，繼續等")
                return
            self.out(f"    仍未到止盈：x0 止盈改到 bid {b} + 1 點 = {new_tp}（改單）")
            x0_tp.update(v=new_tp, abs=new_tp)
            self.issue(B, self.tranche_legs(ask, X0_TP_PIPS, x0_abs_tp=new_tp))

        if 3 not in self.selected:
            return ask, x0_tp
        touched = False

        def closed_at_tp():
            nonlocal touched
            order = self.order(lx["ticket"])
            if order is not None:
                bid, _ = self.quote()
                if order.get("tp") and bid >= order["tp"]:
                    touched = True
            return order is None and self.retired(B, self.x0)

        try:
            self.wait_with_move("x0 觸及止盈平倉", closed_at_tp,
                                X0_MOVE_AFTER, X0_TIMEOUT, move_x0, repeat=X0_MOVE_EVERY)
        except WaitExpired:
            ox, orr = self.order(lx["ticket"]), self.order(lr["ticket"])
            # A missing acknowledgement, stale book, unexpected close or failed
            # modify is a failure. Only a verified, still-open pair may continue.
            stamp = _iso_to_ts((self.gw().get("ea") or {}).get("last_book_at"))
            bid, ask_now = self.quote()
            if (touched or not self.sendable() or not self.idle() or not ox or not orr
                    or stamp is None or abs(self.ops.now() - stamp) > FRESH_S
                    or not 0 < bid <= ask_now < math.inf
                    or not all(math.isfinite(o[k]) for o in (ox, orr) for k in ("sl", "tp", "lots"))
                    or self.retired(B, self.x0) or self.leg(B, self.x0) is None or self.leg(B, self.r) is None
                    or self.n_commands(B, self.x0) != 1 or self.n_commands(B, self.r) != 1
                    or abs(ox["tp"] - x0_tp["v"]) > TOL or bid >= ox["tp"]
                    or abs(ox["sl"] - (fx - SL_PIPS * PIP)) > TOL
                    or (orr["ticket"], round(orr["sl"], 5), orr["tp"]) != r_before
                    or any(abs(o["lots"] - .01) > 1e-9 for o in (ox, orr))
                    or len(self.orders(B)) != 2):
                raise
            self.step_results[3] = "未觸及"
            self.out("  第 3 步未觸及止盈，仍須補驗，繼續其餘步驟")
            return ask, x0_tp
        gone = [e["data"] for e in self.events("leg_gone", B, self.x0)]
        h = gone[-1] if gone else {}
        cp = h.get("close_price")
        tp_hit = cp is not None and (abs(cp - x0_tp["v"]) <= PIP or "tp" in str(h.get("why") or ""))
        self.check("x0 在自己的止盈平倉", tp_hit, f"平倉價 {cp}、說明 {h.get('why')!r}、止盈 {x0_tp['v']}")
        self.check("x0 已退役", self.retired(B, self.x0))
        for i in (1, 2):                                          # 再過兩輪目標：不重開
            self.issue(B, self.tranche_legs(ask, X0_TP_PIPS, x0_abs_tp=x0_tp["abs"]))
            self.ops.sleep(8)
            self.wait(f"第 {i} 輪目標處理完", self.idle, timeout=60)
        self.check("x0 兩輪後仍不重開", self.n_commands(B, self.x0) == 1 and self.leg(B, self.x0) is None
                   and not [o for o in self.orders(B) if o["ticket"] != lr["ticket"]],
                   f"開倉指令 {self.n_commands(B, self.x0)} 次")
        orr = self.order(lr["ticket"])
        self.check("r 仍在、止損止盈沒動",
                   orr is not None and (orr["ticket"], round(orr["sl"], 5), orr["tp"]) == r_before,
                   f"{r_before} → {orr and (orr['ticket'], round(orr['sl'], 5), orr['tp'])}")
        self.check("r 沒有被改單或平倉",
                   not [e for e in self.events("command", B, self.r) if e["data"].get("action") in ("modify", "close")])
        closed = self.wait("x0 的 trade_closed 入帳",
                           lambda: [e["data"] for e in self.events("trade_closed", B)
                                    if e["data"].get("ticket") == lx["ticket"]], timeout=120)
        grp = closed[0].get("group")
        self.check("trade_closed 帶 group", bool(grp) and str(grp).endswith("/" + self.grp), str(grp))

        self.step_results[3] = "通過"
        return ask, x0_tp

    def _restart_check(self, ask, x0_tp):
        # ── 4. 重啟冪等 ──
        self.out("4. 重啟冪等（hold／release 重啟工作站執行器，同一本帳）")
        # A step-four-only rerun skips the wait for take profit. Do not
        # carry an earlier account observation across that shortcut.
        self.poll()
        self._verify_account(self.st)
        tickets_before = sorted(o["ticket"] for p in PIPES for o in self.orders(p))
        n_cmd = self.n_commands_all()
        if self.restart:
            pid = (self.st.get("executor") or {}).get("pid")
            self.held = True  # hold 可能已執行，但回覆遺失，收尾仍須解開
            self._set_hold(True)
            seen = {}

            def stopped():                                         # 狀態檔的 now 停住 ≥ 8 秒（不受兩邊時鐘差影響）
                now_txt = (self.st.get("executor") or {}).get("now")
                if now_txt != seen.get("v"):
                    seen.update(v=now_txt, since=self.ops.now())
                return self.ops.now() - seen["since"] >= 8 or not self.executor_fresh()
            self.wait("執行器停下", stopped, timeout=90, every=3.0)
            self._set_hold(False)
            self.wait("執行器重新拉起並就緒",
                      lambda: (self.st.get("executor") or {}).get("pid") not in (None, pid) and self.sendable()
                      and all(self.strat(p).get("mode") == "live" for p in PIPES), timeout=300, every=5.0)
            self.held = False
            self._verify_account(self.st)
            self.out(f"    執行器 pid {pid} → {(self.st.get('executor') or {}).get('pid')}")
        else:
            self.out("    （--no-restart：略過重啟，只驗重發同一份目標）")
        self.issue(B, self.tranche_legs(ask, X0_TP_PIPS, x0_abs_tp=x0_tp["abs"]))
        self.ops.sleep(10)
        self.wait("重發後處理完", lambda: self.idle() and self.sendable(), timeout=90)
        self.check("重啟＋重發同一份目標：沒有新單、沒有改單",
                   sorted(o["ticket"] for p in PIPES for o in self.orders(p)) == tickets_before
                   and self.n_commands_all() == n_cmd,
                   f"票據 {tickets_before}、演練指令數 {n_cmd}→{self.n_commands_all()}")

    # ── 5. 清倉＋退役＋帳本重算 ──
    def _flat(self):
        book = self.st.get("book") or {}
        # 未變動的持倉不會重複寫帳本，時效以最新 EA 快照判定。
        stamp = _iso_to_ts((self.gw().get("ea") or {}).get("last_book_at"))
        return (stamp is not None and abs(self.ops.now() - stamp) <= FRESH_S
                and self.executor_fresh() and isinstance(book.get("drill_orders"), list)
                and not self.orders(A) and not self.orders(B))

    def cleanup(self) -> bool:
        try:
            ok = self._cleanup()
        except KeyboardInterrupt:
            ok = False
        if not ok:
            self.out(f"  ✗ 收尾尚未核實，恢復連線後請執行 {CLEANUP}")
        return ok

    def _cleanup(self) -> bool:
        ok = True
        self.out("5. 清倉並退役演練條目")
        if self.held:
            try:
                if self.poll().get("held") is not False:
                    self._set_hold(False)
                self.held = False
                self.wait("執行器重新拉起", lambda: self.executor_fresh(), timeout=300, every=5.0)
            except (OSError, RuntimeError, ValueError) as e:
                self.out(f"  ✗ 執行器沒有重新拉起（{e}）：請在辦公室面板啟動執行器，或執行 "
                         f"scripts/deploy_edge.py --host {HOST} release；再跑本腳本 --cleanup")
                return False
        try:
            self.poll()
            self._verify_account(self.st)
            self.started = True
            if self.st.get("held") is not False or not isinstance(self.st["packages"].get("inbox_ready"), list):
                raise Fail("工作站仍暫停或收件狀態無法核實，請確認新版觀測指令及原暫停原因")
            if not self.st["packages"].get("active_version"):
                raise Fail("未取得有效的工作站包狀態")
            es = self.st["packages"].get("entry_state") or {}
            for p in PIPES:
                if (es.get(p) or {}).get("role") == "active":
                    try:
                        self.issue(p, [])
                    except Disconnected:
                        raise
                    except Fail as e:
                        self.out(f"    {p} 空目標沒送成（{e}）：靠退役時工作站自動補空目標")
            try:
                self.wait("演練 magic 全部平掉", lambda: self._flat() and self.idle(),
                          timeout=180)
                self.out("  ✓ 演練 magic 名下已無票據")
            except Disconnected:
                raise
            except Fail as e:
                ok = False
                self.out(f"  ✗ {e}；繼續推移除包（退役時工作站會再補空目標）")
            self.wait("沒有待生效的包（演練包的保留條目要等各自周期收盤）",
                      lambda: self.st["packages"].get("active_version") and not self.st["packages"].get("staged")
                      and not self.st["packages"].get("inbox_ready"), timeout=1200, every=10.0)
            self._reconcile_cleanup()
            es = self.st["packages"].get("entry_state") or {}
            if any((es.get(p) or {}).get("role") == "active" for p in PIPES):
                res = self._package([], NOTE_END)
                self.final_version = res["version"]
                final_sha = res["package_sha256"]
                self.out(f"    已推移除包 v{res['version']}（演練條目進退役：{res['retiring']}）")
            else:
                self.out("    演練條目已不在生效中：不必推移除包")

            def retired_done():
                pk_ = self.st["packages"]
                if not pk_.get("active_version") or not self.executor_fresh():
                    return False
                es_ = pk_.get("entry_state") or {}
                ret = pk_.get("retiring") or {}
                return all(es_.get(p) is None or (ret.get(p) or {}).get("done") for p in PIPES)
            self.wait("演練條目退役完畢", retired_done, timeout=600, every=10.0)
            self.out("  ✓ 演練條目退役完畢")
            self.wait("演練 magic 名下無票據（退役後）", self._flat, timeout=180)
            st = self.poll(replay=True)
            rp = st.get("replay") or {}
            self.out(f"帳本重算：風控決定 {rp.get('decisions')} 筆、擋下 {rp.get('refused')} 筆、"
                     f"不一致 {rp.get('mismatches')} 筆")
            if not rp.get("ok"):
                ok = False
            if self.final_version is not None:
                try:
                    self.wait(f"移除包 v{self.final_version} 生效（保留條目等各自周期收盤）",
                              lambda: self.st["packages"].get("active_version") == self.final_version
                              and self.st["packages"].get("active_package_sha256") == final_sha,
                              timeout=1200, every=15.0)
                    self.out(f"  ✓ 工作站生效版本 v{self.final_version}")
                except Fail as e:
                    ok = False
                    self.out(f"  ！{e}（移除包尚未核實生效）")
        except (OSError, RuntimeError, ValueError, KeyError) as e:
            ok = False
            self.out(f"  ✗ 清倉／退役未完成（{e}）")
        return ok


def print_plan(acc: Acceptance, out=print) -> int:
    out(f"工作站 {HOST}；演練管道 {A}（magic {MAGICS[A]}，0.01 手）、{B}（magic {MAGICS[B]}，0.02 手分兩段各 0.01）")
    try:
        info = acc.preflight(for_plan=True)
    except Exception as e:  # noqa: BLE001 - 乾跑只報告
        out(f"讀不到工作站狀態：{e}（工作站還沒部署含 fx edge drill-status 的版本？先 scripts/deploy_edge.py push）")
        return 1
    out(f"工作站現況：帳號 {info['account']}；生效 v{info['active_version']}（總台記錄 v{info['expected_version']}）；"
        f"待生效 {info['staged']}；送單 {info['send']}；票據 {info['orders']}；持倉上限 {info['max_positions']}")
    nv = acc.desk.next_version()
    out("計劃：")
    out(f"  1. 推演練包 v{nv}：沿用 v{info['expected_version']} 的全部條目與風控，加 {A}、{B}（M1、mode exec、特批）")
    out(f"  2. a 掛買入停損（ask + 2 點；止損 {SL_PIPS}／止盈 {TP_PIPS} 點相對成交價）；{PEND_MOVE_AFTER // 60} 分鐘沒成交 ⟹"
        f" 挪到 ask + 0.5 點；最多 {PEND_TIMEOUT // 60} 分鐘；驗重錨後收掉")
    out(f"  3. b 分兩段市價開倉 x0（止盈成交價 + {X0_TP_PIPS} 點）、r（無止盈）；{X0_MOVE_AFTER // 60} 分鐘沒到 ⟹ x0 止盈改到 "
        f"bid + 1 點，之後每 {X0_MOVE_EVERY // 60} 分鐘再收近；最多 {X0_TIMEOUT // 60} 分鐘；驗 x0 退役不重開、r 不動、group")
    out("  4. " + ("hold／release 重啟工作站執行器（約 10–30 秒全停；eur-ma／eur-cz1 只靠券商端止損止盈）" if acc.restart
                   else "不重啟（--no-restart）") + "；重發同一份目標 ⟹ 沒有新單、沒有改單")
    out(f"  5. 空目標清倉 → 推移除包 v{nv + 1}（演練條目退役）→ 工作站帳本重算風控決定")
    if info["problems"]:
        out("此刻預檢不會過：")
        for p in info["problems"]:
            out(f"  ✗ {p}")
    else:
        out("此刻預檢可過（實跑時會再檢一次，並要求網關可送）。")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan", action="store_true", help="只讀工作站狀態並印計劃（不推包、不下單）")
    ap.add_argument("--cleanup", action="store_true", help="只做第 5 步：清倉並退役演練條目")
    ap.add_argument("--steps", type=selected_steps,
                    help="只補驗指定步驟，例如 3 或 3,4。仍會預檢、推演練包、建立必要持倉並清倉退役")
    ap.add_argument("--login", type=int, help="要求 MT4 當下登入的就是這個模擬帳號（例如 52158008）")
    ap.add_argument("--no-restart", action="store_true", help="第 4 步不重啟執行器（只驗重發冪等）")
    ap.add_argument("--outage-timeout", type=float, default=600.0, help="每步可等待 SSH 恢復的總秒數（預設 600）")
    args = ap.parse_args(argv)
    if args.steps is not None and (args.plan or args.cleanup):
        ap.error("--steps 不可與 --plan 或 --cleanup 合用")
    if not math.isfinite(args.outage_timeout) or args.outage_timeout <= 0:
        ap.error("--outage-timeout 必須是正數")
    from fx.data import config
    from fx.live.package_cmd import Desk, context_from_settings
    from fx.shadow.hosts import load_hosts
    st = config.settings()
    host = load_hosts(st).get(HOST)
    if host is None or not host.enabled:
        sys.exit(f"工作站 {HOST} 未啟用或未登記")
    ops = RemoteOps(host)
    pull = ((st.get("edge") or {}).get("pull") or {})
    remote_root = ((pull.get("hosts") or {}).get(HOST) or {}).get("remote_root") or host.remote_root
    ops.remote = TimedRemote(ops, remote_root)
    desk = Desk(context_from_settings(st, remote_factory=lambda _: ops.remote), HOST)
    acc = Acceptance(ops, desk, out=lambda s: print(s, flush=True), expect_login=args.login,
                     restart=not args.no_restart, outage_timeout=args.outage_timeout, steps=args.steps or (2, 3, 4))
    if args.plan:
        return print_plan(acc)
    if args.cleanup:
        return 0 if acc.cleanup() else 1
    return acc.run()


if __name__ == "__main__":
    sys.exit(main())
