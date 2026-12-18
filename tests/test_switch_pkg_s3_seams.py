"""S3 架構收斂專項回歸測試：
1. Receiver 跨券商換服與精度變更的補缺點差視窗隔離；
2. Master estimate_asks 同源精度體制截斷與跨來源點差單位對齊；
3. PackageCmd Desk._account / Desk.draft 無掛載草稿的即時帳戶防呆。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from fx.bridge.livestore import LIVE_COLS
from fx.bridge.receiver import BridgeConfig, Receiver
from fx.data import config
from fx.live import package_cmd as pc
from fx.master.estimate import estimate_asks
from fx.master.policy import load_policy, validate
from fx.shadow.journal import Journal

SYMS = {"EURUSD": config.symbol("EURUSD"), "XAUUSD": config.symbol("XAUUSD")}
OFF = 7200


def ts(s: str) -> int:
    return int(pd.Timestamp(s, tz="UTC").timestamp())


class Clock:
    def __init__(self, t: float):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


def env_hdr(server_t: int, gmt: int, server: str, company: str = "Broker Ltd") -> dict:
    return {
        "proto": 1,
        "ea": "1.0",
        "source": {"server": server, "company": company},
        "times": {"server": server_t, "gmt": gmt, "local": gmt + 28800},
    }


def make_bar(utc: int, *, off: int = OFF, live: bool = True, price: float = 1.10,
             spread_pts: float = 10.0, digits: int = 5) -> dict:
    p = round(price, digits)
    step = 10.0 ** -digits
    b = {
        "t": utc + off,
        "o": p,
        "h": round(p + 20 * step, digits),
        "l": round(p - 10 * step, digits),
        "c": p,
        "v": 10,
        "bf": 0 if live else 1,
    }
    if live:
        b["off"] = off
        b["sp"] = {"c": int(round(spread_pts)), "max": int(round(spread_pts)) + 2, "avg": float(spread_pts), "n": 30}
    return b


def bars_pkt(bars: list[dict], now: int, *, server: str, sym: str = "EURUSD",
             digits: int = 5, off: int = OFF) -> dict:
    return {
        **env_hdr(now + off, now, server),
        "sym": sym,
        "digits": digits,
        "point": 10.0 ** -digits,
        "spread_now": 10,
        "range": {"from": bars[0]["t"], "to": bars[-1]["t"]},
        "bars": bars,
    }


def post_bars(rec: Receiver, pkt: dict, *, workstation: str = "windows-office") -> tuple[int, dict]:
    return rec.handle("/bridge/v1/bars", json.dumps(pkt).encode("utf-8"), workstation=workstation)


# ── 1. Receiver 跨券商換服與精度隔離 ─────────────────────────────

def test_receiver_server_switch_isolates_backfill_spread_window(tmp_path):
    ws = "windows-office"
    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, history_check=False)
    clock = Clock(ts("2026-02-02 10:15:00"))
    rec = Receiver(cfg, SYMS, tmp_path / "live", tmp_path / "state.json", now=clock, workstation=ws)

    # 1) 舊券商 Server-WideSpread：累積 3 個交易日（週一～週三）寬點差 50 pts 實時樣本
    for day in ("2026-02-02", "2026-02-03", "2026-02-04"):
        base = ts(f"{day} 10:00:00")
        live_bars = [make_bar(base + 60 * i, live=True, spread_pts=50.0) for i in range(11)]
        clock.t = base + 60 * 11 + 5
        st, out = post_bars(rec, bars_pkt(live_bars, int(clock.t), server="Server-WideSpread"))
        assert st == 200 and out["ok"], out

    # 2) 週四切到低點差券商 Server-TightECN（觸發 server_switches）
    switch_day = "2026-02-05"
    switch_base = ts(f"{switch_day} 09:00:00")
    # 先送幾根實時根以觸發換服並建立新時差分段，但不足 2 個交易日的同時段樣本
    warm_bars = [make_bar(switch_base + 60 * i, live=True, spread_pts=4.0) for i in range(3)]
    clock.t = switch_base + 60 * 3 + 5
    st, out = post_bars(rec, bars_pkt(warm_bars, int(clock.t), server="Server-TightECN"))
    assert st == 200 and out["ok"], out
    assert len(rec.state["sources"][ws]["server_switches"]) == 1
    assert rec._server_switch_floor(ws) == pd.Timestamp(int(clock.t), unit="s", tz="UTC")

    # 切換初期收到週四 10:05 補缺根：不得借用 Server-WideSpread 的 50 pts，應標記未填補
    bf_early_t = ts(f"{switch_day} 10:05:00")
    clock.t = bf_early_t + 120
    st, out = post_bars(
        rec,
        bars_pkt([make_bar(bf_early_t, live=False)], int(clock.t), server="Server-TightECN"),
    )
    assert st == 200 and out["ok"], out
    stored_early = rec.store.read(ws, "EURUSD", start=pd.Timestamp(bf_early_t, unit="s", tz="UTC"))
    row_early = stored_early.loc[stored_early["time"] == pd.Timestamp(bf_early_t, unit="s", tz="UTC")].iloc[0]
    assert row_early["ask_rule"] == "missing_prior_session_spread"
    assert np.isnan(row_early["ask_spread_pts"])
    assert np.isnan(row_early["ask_close"])

    # 3) 在 Server-TightECN 累積 2 個交易日（週四 10:00 與週五 10:00）低點差 4 pts 實時樣本
    for day in ("2026-02-05", "2026-02-06"):
        base = ts(f"{day} 10:00:00")
        live_bars = [make_bar(base + 60 * i, live=True, spread_pts=4.0) for i in range(11)]
        clock.t = base + 60 * 11 + 5
        st, out = post_bars(rec, bars_pkt(live_bars, int(clock.t), server="Server-TightECN"))
        assert st == 200 and out["ok"], out

    # 4) 下週一 10:05 收到補缺根：只用 Server-TightECN 的 4 pts 重建，絕不混入 50 pts
    bf_later_t = ts("2026-02-09 10:05:00")
    clock.t = bf_later_t + 120
    st, out = post_bars(
        rec,
        bars_pkt([make_bar(bf_later_t, live=False, price=1.12)], int(clock.t), server="Server-TightECN"),
    )
    assert st == 200 and out["ok"]
    stored_later = rec.store.read(ws, "EURUSD", start=pd.Timestamp(bf_later_t, unit="s", tz="UTC"))
    row_later = stored_later.loc[stored_later["time"] == pd.Timestamp(bf_later_t, unit="s", tz="UTC")].iloc[0]
    assert row_later["ask_rule"] == "fill_previous_sessions_median"
    assert row_later["ask_spread_pts"] == pytest.approx(4.0)
    assert row_later["ask_close"] == pytest.approx(round(1.12 + 4.0 * 0.00001, 5))


def test_receiver_same_server_digits_change_isolates_backfill_spread(tmp_path):
    ws = "windows-office"
    cfg = BridgeConfig(symbol_map={"XAUUSD": "XAUUSD"}, history_check=False)
    clock = Clock(ts("2026-02-02 10:15:00"))
    rec = Receiver(cfg, SYMS, tmp_path / "live", tmp_path / "state.json", now=clock, workstation=ws)

    # 1) 同券商先以 2 位精度寫入 3 個交易日實時樣本（spread=30 pts, point=0.01）
    for day in ("2026-02-02", "2026-02-03", "2026-02-04"):
        base = ts(f"{day} 10:00:00")
        live_bars = [make_bar(base + 60 * i, live=True, price=2900.0, spread_pts=30.0, digits=2) for i in range(11)]
        clock.t = base + 60 * 11 + 5
        st, out = post_bars(
            rec,
            bars_pkt(live_bars, int(clock.t), server="Broker-Same01", sym="XAUUSD", digits=2),
        )
        assert st == 200 and out["ok"], out

    # 2) 同券商改成 3 位精度：尚未累積 3 位實時樣本時，3 位補缺根不可混用 2 位 30 pts
    bf_t1 = ts("2026-02-05 10:05:00")
    clock.t = bf_t1 + 120
    st, out = post_bars(
        rec,
        bars_pkt([make_bar(bf_t1, live=False, price=2910.0, digits=3)], int(clock.t),
                 server="Broker-Same01", sym="XAUUSD", digits=3),
    )
    assert st == 200 and out["ok"], out
    df1 = rec.store.read(ws, "XAUUSD", start=pd.Timestamp(bf_t1, unit="s", tz="UTC"))
    r1 = df1.loc[df1["time"] == pd.Timestamp(bf_t1, unit="s", tz="UTC")].iloc[0]
    assert r1["ask_rule"] == "missing_prior_session_spread"
    assert np.isnan(r1["ask_spread_pts"])

    # 3) 累積 2 個交易日 3 位實時樣本（spread=250 pts, point=0.001）後，3 位補缺根只按 250 pts 重建
    for day in ("2026-02-05", "2026-02-06"):
        base = ts(f"{day} 10:00:00")
        live_bars = [make_bar(base + 60 * i, live=True, price=2910.0, spread_pts=250.0, digits=3) for i in range(11)]
        clock.t = base + 60 * 11 + 5
        st, out = post_bars(
            rec,
            bars_pkt(live_bars, int(clock.t), server="Broker-Same01", sym="XAUUSD", digits=3),
        )
        assert st == 200 and out["ok"], out

    bf_t2 = ts("2026-02-09 10:05:00")
    clock.t = bf_t2 + 120
    st, out = post_bars(
        rec,
        bars_pkt([make_bar(bf_t2, live=False, price=2920.0, digits=3)], int(clock.t),
                 server="Broker-Same01", sym="XAUUSD", digits=3),
    )
    assert st == 200 and out["ok"]
    df2 = rec.store.read(ws, "XAUUSD", start=pd.Timestamp(bf_t2, unit="s", tz="UTC"))
    r2 = df2.loc[df2["time"] == pd.Timestamp(bf_t2, unit="s", tz="UTC")].iloc[0]
    assert r2["ask_rule"] == "fill_previous_sessions_median"
    assert r2["ask_spread_pts"] == pytest.approx(250.0)
    assert r2["ask_close"] == pytest.approx(round(2920.0 + 250.0 * 0.001, 3))


def test_receiver_server_switch_floor_handles_edge_cases(tmp_path):
    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, history_check=False)
    rec = Receiver(cfg, SYMS, tmp_path / "live", tmp_path / "state.json")
    assert rec._server_switch_floor("src-a") is None
    rec._src("src-a")["server_switches"] = [{"at": "not-a-timestamp"}]
    assert rec._server_switch_floor("src-a") is None
    rec._src("src-a")["server_switches"] = [{"at": "2026-03-05T10:00:00"}]
    assert rec._server_switch_floor("src-a") == pd.Timestamp("2026-03-05T10:00:00Z")


# ── 2. Master estimate_asks 精度體制截斷與跨精度單位對齊 ───────────────

def _xau_policy(sources: list[str]) -> dict:
    pol = json.loads(json.dumps(load_policy()))
    pol["symbols"] = ["XAUUSD"]
    pol["priority"] = list(sources)
    pol["serve"] = {"XAUUSD": False}
    pol["ask_estimate"]["fixed_spread_pips"] = {"XAUUSD": 4.0}
    for key in ("max_dev_pips", "max_spread_pips"):
        pol["cross_check"][key] = {"XAUUSD": pol["cross_check"][key]["XAUUSD"]}
    pol["source_digits"] = {s: {"XAUUSD": 3} for s in sources}
    return validate(pol)


def _obs_rows(days: list[str], *, spread_pts: float, digits: int, point: float,
              bid: float = 2900.0, minutes=range(-5, 6)) -> pd.DataFrame:
    out = []
    for day in days:
        base = pd.Timestamp(f"{day}T10:00:00Z")
        for m in minutes:
            t = base + pd.Timedelta(minutes=m)
            row = {c: np.nan for c in LIVE_COLS}
            row.update(
                time=t,
                bid_open=bid,
                bid_high=bid + 0.5,
                bid_low=bid - 0.5,
                bid_close=bid,
                ticks=10,
                spread_close=spread_pts,
                spread_max=spread_pts,
                spread_avg=spread_pts,
                spread_n=10,
                backfill=False,
                ask_rule="live_avg",
                point=point,
                digits=digits,
                recv_time=t + pd.Timedelta(seconds=62),
                offset_s=0,
                offset_from="bar",
                time_server=0,
            )
            out.append(row)
    return pd.DataFrame(out, columns=LIVE_COLS)


def _target_row(time_iso: str, *, source: str, digits: int, point: float, bid: float = 2910.0) -> dict:
    t = pd.Timestamp(time_iso)
    tau = int((t + pd.Timedelta(minutes=5)).value)
    return {
        "t": int(t.value),
        "tau": tau,
        "source": source,
        "row": {
            "time": t,
            "bid_open": bid,
            "bid_high": bid + 0.5,
            "bid_low": bid - 0.5,
            "bid_close": bid,
            "point": point,
            "digits": digits,
        },
    }


def test_estimate_asks_own_digits_regime_truncation_and_replay_determinism():
    src_a = "source-a"
    policy = _xau_policy([src_a])
    session = SYMS["XAUUSD"]["session"]
    pip_size = float(SYMS["XAUUSD"]["pip_size"])

    # 舊體制：3 個交易日 digits=2, point=0.01, spread_avg=30
    old_2d = _obs_rows(["2026-02-02", "2026-02-03", "2026-02-04"], spread_pts=30.0, digits=2, point=0.01)
    # 新體制僅 1 個交易日 digits=3（不足 min_sessions=2）：絕不可借用舊 digits=2 的 30 pts
    new_3d_one_day = _obs_rows(["2026-02-05"], spread_pts=250.0, digits=3, point=0.001)
    target_early = _target_row("2026-02-06T10:00:00Z", source=src_a, digits=3, point=0.001, bid=2910.0)
    res_early = estimate_asks([target_early], {src_a: pd.concat([old_2d, new_3d_one_day], ignore_index=True)},
                              "XAUUSD", session, policy, pip_size)
    assert res_early[0]["ask_rule"] == "master_est_fixed"
    assert res_early[0]["ask_spread_pts"] == pytest.approx(4.0 * pip_size / 0.001)

    # 新體制滿 2 個交易日 digits=3（2026-02-05, 2026-02-06）：只用新體制 250.0 pts，不混入舊 30 pts
    new_3d_two_days = _obs_rows(["2026-02-05", "2026-02-06"], spread_pts=250.0, digits=3, point=0.001)
    obs_full = pd.concat([old_2d, new_3d_two_days], ignore_index=True)
    target_ready = _target_row("2026-02-09T10:00:00Z", source=src_a, digits=3, point=0.001, bid=2920.0)
    res1 = estimate_asks([target_ready], {src_a: obs_full}, "XAUUSD", session, policy, pip_size)
    # 打亂列順序重放必須 100% 確定一致
    obs_shuffled = obs_full.sample(frac=1.0, random_state=42).reset_index(drop=True)
    res2 = estimate_asks([target_ready], {src_a: obs_shuffled}, "XAUUSD", session, policy, pip_size)
    assert res1 == res2
    assert res1[0]["ask_rule"] == "master_est_own"
    assert res1[0]["ask_spread_pts"] == pytest.approx(250.0)
    assert res1[0]["ask_close"] == pytest.approx(round(2920.0 + 250.0 * 0.001, 3))


def test_estimate_asks_cross_source_pooling_aligns_point_units_and_factor():
    src_a, src_b = "source-a", "source-b"
    policy = _xau_policy([src_a, src_b])
    session = SYMS["XAUUSD"]["session"]
    pip_size = float(SYMS["XAUUSD"]["pip_size"])

    # 來源 B 為 2 位黃金（point=0.01, spread_avg=25 -> 等價 3 位點差 250.0 pts）
    obs_b = _obs_rows(["2026-03-02", "2026-03-03", "2026-03-04"], spread_pts=25.0, digits=2, point=0.01)
    # 額外混入一筆無效 point<=0 的列，確認會被安全過濾
    bad_row = obs_b.iloc[[0]].copy()
    bad_row["point"] = 0.0
    bad_row["spread_avg"] = 9999.0
    obs_b_with_bad = pd.concat([obs_b, bad_row], ignore_index=True)

    target_a = _target_row("2026-03-05T10:00:00Z", source=src_a, digits=3, point=0.001, bid=2915.0)
    res = estimate_asks([target_a], {src_a: pd.DataFrame(columns=LIVE_COLS), src_b: obs_b_with_bad},
                        "XAUUSD", session, policy, pip_size)
    assert res[0]["ask_rule"] == "master_est_pooled"
    assert res[0]["ask_spread_pts"] == pytest.approx(250.0)
    assert res[0]["ask_close"] == pytest.approx(round(2915.0 + 250.0 * 0.001, 3))

    # 同時驗證 _factor 在跨精度共同分鐘上對齊單位：
    # 來源 A 在 09:00..09:29（不在 10:00 視窗內）有 30 分鐘 digits=3, point=0.001, spread=300 pts；
    # 來源 B 在同一 09:00..09:29 有 30 分鐘 digits=2, point=0.01, spread=25 pts（換算後 250 pts）
    # ⟹ factor 應為 300 / 250 = 1.2，而非 300 / 25 = 12.0！
    policy["ask_estimate"]["factor_min_common_minutes"] = 10
    obs_a_common = _obs_rows(["2026-03-04"], spread_pts=300.0, digits=3, point=0.001, minutes=range(-60, -30))
    obs_b_common = _obs_rows(["2026-03-04"], spread_pts=25.0, digits=2, point=0.01, minutes=range(-60, -30))
    obs_b_all = pd.concat([obs_b, obs_b_common], ignore_index=True)
    res_fac = estimate_asks([target_a], {src_a: obs_a_common, src_b: obs_b_all},
                            "XAUUSD", session, policy, pip_size)
    assert res_fac[0]["ask_rule"] == "master_est_pooled"
    assert res_fac[0]["estimate"]["factor"] == pytest.approx(1.2)
    assert res_fac[0]["ask_spread_pts"] == pytest.approx(300.0)


# ── 3. PackageCmd Desk._account / Desk.draft 無掛載即時帳戶防呆 ─────────

DEPS = "d" * 64
WS = "windows-office"
NOW = "2026-12-14T08:00:00+00:00"
RISK = {"per_trade_risk_pct": 1.0, "max_open_risk_pct": 4.0, "breaker": {"daily_loss_pct": 1.5},
        "risk_buffer_pips": {"EURUSD": 1.6}}
ROUTING = {
    "active_account": "demo02",
    "accounts": {"demo02": {"server": "FXCM-USDDemo02", "login": None, "require_demo": True}},
    "symbol_map": {"EURUSD": "EURUSD"},
    "lot_policy": {"base_lots": 0.01},
    "probe": {"symbol": "EURUSD", "magics": [20263001, 20269902]},
    "strategies": [],
}


class PkgEnv:
    def __init__(self, tmp: Path, source_workstations: dict):
        self.tmp = tmp
        self.shadow = tmp / "shadow"
        self.shadow.mkdir()
        self.registry: dict[str, dict] = {}
        routing = tmp / "live_routing.yaml"
        routing.write_text(yaml.safe_dump(ROUTING, allow_unicode=True), encoding="utf-8")
        self.ctx = pc.Context(
            packages_dir=tmp / "packages",
            shadow_root=self.shadow,
            edge_dir=tmp / "edge",
            mounts_dir=tmp / "mounts",
            routing_path=routing,
            key_file=tmp / "secrets" / "package_ed25519.key",
            risk=RISK,
            source_workstations=dict(source_workstations),
            judge_fn=self._judge,
            tradable_fn=lambda: {"EURUSD"},
            deps_fn=lambda: DEPS,
            remote_factory=None,
            clock=lambda: NOW,
        )
        pc.keygen(self.ctx.key_file)

    def _judge(self, code: str) -> dict:
        checks = [{"key": k, "ok": True} for k in ("frozen", "screen", "holdout", "shadow", "symbol")]
        return {"strategy": code, "version": 1, "checks": checks, "reasons": [], "symbol": "EURUSD"}

    def add_pipe(self, name: str = "p-eur", strategy: str = "yt_alpha") -> None:
        cfg = {
            "id": name, "strategy": strategy, "version": 1, "symbol": "EURUSD", "timeframe": "M15",
            "code_sha256": "b" * 64, "sheet_sha256": "c" * 64, "deps_sha256": DEPS,
        }
        Journal(self.shadow / name).create(cfg, b"code")
        self.registry[name] = {"host": WS, "phase": "edge", "since": "2026-12-14T00:00:00Z"}
        (self.shadow / "_edge.json").write_text(json.dumps(self.registry), encoding="utf-8")

    def write_gateway(self, payload: dict) -> None:
        p = self.ctx.edge_dir / WS / "gateway" / "latest.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload), encoding="utf-8")

    @property
    def desk(self) -> pc.Desk:
        return pc.Desk(self.ctx, WS)


def test_desk_account_no_gateway_or_matching_server_uses_static_candidate(tmp_path):
    env = PkgEnv(tmp_path, {"fxcm-usdreal03": WS})
    env.add_pipe()
    # 無 gateway/latest.json ⟹ 照舊取靜態設定
    d1 = env.desk.draft(["p-eur"])
    assert d1["account"] == "fxcm-usdreal03"

    # gateway/latest.json 伺服器與靜態設定一致 ⟹ 照舊取靜態設定
    env.write_gateway({"current": True, "server": "FXCM-USDReal03", "login": 123456})
    d2 = env.desk.draft(["p-eur"])
    assert d2["account"] == "fxcm-usdreal03"

    # gateway/latest.json 過期（current=False）⟹ 不誤報衝突，照舊取靜態設定
    env.write_gateway({"current": False, "server": "ICMarketsSC-Live01", "login": 999999})
    d3 = env.desk.draft(["p-eur"])
    assert d3["account"] == "fxcm-usdreal03"


def test_desk_account_instance_prefix_matches_live_server(tmp_path):
    env = PkgEnv(tmp_path, {"fxcm-usdreal03-i-abcdef123456": WS})
    env.add_pipe()
    env.write_gateway({"current": True, "server": "FXCM-USDReal03"})
    d = env.desk.draft(["p-eur"])
    assert d["account"] == "fxcm-usdreal03-i-abcdef123456"


def test_desk_account_conflicts_fail_closed_and_allow_explicit_account(tmp_path):
    env = PkgEnv(tmp_path, {"fxcm-usdreal03": WS})
    env.add_pipe()
    env.write_gateway({"current": True, "server": "ICMarketsSC-Live01", "login": 777777})

    with pytest.raises(pc.PackageCmdError) as exc_info:
        env.desk.draft(["p-eur"])
    assert exc_info.value.status == 409
    msg = str(exc_info.value)
    assert "icmarketssc-live01" in msg and "fxcm-usdreal03" in msg and "明確指定帳戶" in msg

    # 明確指定 --account 後可成功起草
    d = env.desk.draft(["p-eur"], account="icmarketssc-live01")
    assert d["account"] == "icmarketssc-live01"


def test_desk_account_unconfigured_workstation_resolves_from_live_gateway(tmp_path):
    env = PkgEnv(tmp_path, {"fxcm-usddemo02": "windows-mt4"})
    env.add_pipe()

    # 無 gateway 時照舊失敗
    with pytest.raises(pc.PackageCmdError) as exc_info:
        env.desk.draft(["p-eur"])
    assert exc_info.value.status == 409

    # 有 current=True 的 gateway 伺服器時自動解析 live_acct
    env.write_gateway({"current": True, "server": "ICMarketsSC-Live01", "login": 888888})
    d = env.desk.draft(["p-eur"])
    assert d["account"] == "icmarketssc-live01"


def test_desk_account_multiple_static_candidates_still_requires_explicit_account(tmp_path):
    env = PkgEnv(tmp_path, {"acct-a": WS, "acct-b": WS})
    env.add_pipe()
    env.write_gateway({"current": True, "server": "acct-a"})
    with pytest.raises(pc.PackageCmdError, match="請指定帳戶") as exc_info:
        env.desk.draft(["p-eur"])
    assert exc_info.value.status == 409
