"""下單網關測試台：真網關（HTTP，127.0.0.1:0）+ 模擬下單 EA + 模擬券商，共用一個假時鐘，逐秒推進。"""
from __future__ import annotations

import dataclasses
import json
import threading

import pandas as pd

from fx.data import config as data_config
from fx.live import drill, gateway_http, routing
from fx.live.gateway import ACTIVE
from fx.live.sim_broker import Clock, SimBroker, SimLink, SimOrderEA, SimTerminal

LOGIN = 52147990
SERVER = "FXCM-USDDemo02"
TOKEN = "gateway-test-token-0123456789"


def write_rules(rules_dir, mode="hedging", server=SERVER):
    rules_dir.mkdir(parents=True, exist_ok=True)
    (rules_dir / f"{server}.json").write_text(json.dumps({"schema": "fx.broker_probe", "schema_version": 1,
                                                          "server": server, "mode": mode}), encoding="utf-8")


class Rig:
    def __init__(self, tmp, *, hedging=True, fifo=False, send=True, login=LOGIN, rules="hedging",
                 trade_mode="demo", broker_login=LOGIN, probe=False, stop_level=10, freeze_level=0, overrides=None):
        self.tmp = tmp
        self.clock = Clock()
        self.cfg = routing.load(data_config.settings())
        acct = dataclasses.replace(self.cfg.account, login=login)
        self.cfg = dataclasses.replace(self.cfg, account=acct, send_enabled=send, directory=tmp / "gw",
                                       rules_dir=tmp / "rules", targets_dir=tmp / "targets", **(overrides or {}))
        if rules:
            write_rules(self.cfg.rules_dir, rules)
        self.broker = SimBroker(self.clock, hedging=hedging, fifo=fifo, login=broker_login, trade_mode=trade_mode,
                                stop_level=stop_level, freeze_level=freeze_level)
        # 模擬券商的合約大小跟網關設定走（含 live_routing.yaml 的 broker_contract_size：FXCM XAUUSD 一手 = 1 盎司）
        self.broker.contract.update({s: float(sp["contract_size"]) for s, sp in self.cfg.symbol_specs.items()
                                     if s in self.broker.contract})
        self.terminal = SimTerminal(self.broker)
        self.probe = probe
        self.ticking = True                   # 報價每秒在跳（組合風控以報價多久沒跳判行情陳舊）
        self._start_gateway()
        self.link = SimLink(self.port, self.clock, TOKEN)
        self.ea = SimOrderEA(self.terminal, self.link, self.clock)

    # ── 網關生命週期 ─────────────────────────────────
    def _start_gateway(self, port=0):
        self.srv = gateway_http.make(self.cfg, token=TOKEN, port=port, now=self.clock, probe=self.probe)
        self.gw = self.srv.gateway
        if self.probe:
            from fx.live.probe import ProbeRunner
            self.gw.probe = ProbeRunner(self.gw)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def stop_gateway(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.gw.close()

    def restart_gateway(self):
        self.stop_gateway()
        self._start_gateway(port=self.port)

    def restart_ea(self, *, lose_files=False):
        if lose_files:
            self.terminal.files.clear()
        self.ea = SimOrderEA(self.terminal, self.link, self.clock)

    def close(self):
        self.stop_gateway()

    # ── 推進 ───────────────────────────────────────
    def run(self, seconds=1):
        for _ in range(int(seconds)):
            if self.ticking:
                self.broker.tick()
            self.ea.on_timer()
            self.gw.tick()
            self.clock.advance(1)

    def now(self):
        return pd.Timestamp(self.clock(), unit="s", tz="UTC")

    def wait_ready(self, max_s=60):
        """跑到網關「重啟／重連後可新增風險」（連續兩份報價新鮮的快照 + 已對賬）。"""
        step = int(self.cfg.timing.book_s)                    # 整份快照週期地推進：不改變之後快照落在哪一秒
        for _ in range(0, max_s, step):
            if self.gw.book is not None and self.gw.ready_note() is None:
                return True
            self.run(step)
        return self.gw.book is not None and self.gw.ready_note() is None

    def emit(self, step, validity=pd.Timedelta(hours=2)):
        return drill.emit(self.cfg.targets_dir, step, ref_price=self.broker.symbols["EURUSD"]["bid"], now=self.now(),
                          validity=validity)

    def converged(self) -> bool:
        st = self.gw.status()
        if any(c["state"] in ACTIVE for c in self.gw.commands.values()):
            return False
        return all(s["converged"] is not False for s in st["strategies"].values())

    def settle(self, max_s=120):
        self.run(2)
        for _ in range(max_s):
            if self.converged() and self.ea.unacked == []:
                self.run(2)
                if self.converged():
                    return True
            self.run(1)
        return False

    def mine(self, pipeline="drill-demo-a"):
        magic = self.cfg.strategies[pipeline].magic
        return [o for o in self.broker.orders.values() if o["magic"] == magic]

    def events(self, kind):
        return list(self.gw.journal.events(kind=kind))
