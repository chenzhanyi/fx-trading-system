"""架構收斂包 S1 專項測試：單品種主 K 線指紋穩定性、跨平台採集定位、CLI 與 E2 工作站對齊。"""
from __future__ import annotations

import copy
import json
import shutil
import zipfile
from argparse import Namespace
from pathlib import Path

import pandas as pd
import pytest
import yaml

from fx.bridge import collection
from fx.bridge.livestore import LiveStore
from fx.data import config
from fx.live.fx_next_lane import MarketFeed
from fx.master import cli as master_cli
from fx.master import policy as master_policy
from fx.master.adapters import MasterLiveStore, wrap
from fx.master.builder import MasterBuilder
from fx.master.policy import (
    PolicyError,
    apply_live_collection,
    expand_policy_symbols,
    load_policy,
    policy_sha256,
    validate,
)
from fx.master.store import MasterStore
from fx.shadow import compose, edge_cmd
from fx.shadow.feed import ContinuousLiveStore
from fx.shadow.runner import BrokerEmpty

BASE_SYMS = {"EURUSD": config.symbol("EURUSD"), "XAUUSD": config.symbol("XAUUSD")}


def _make_bars(t0: pd.Timestamp, *, n: int = 4, price: float = 1.10000, digits: int = 5,
               spread_pts: float = 10.0) -> pd.DataFrame:
    point = 10.0 ** -digits
    rows = []
    for i in range(n):
        bar_t = t0 + pd.Timedelta(minutes=i)
        recv_t = bar_t + pd.Timedelta(seconds=61)
        p = round(price + i * 5 * point, digits)
        sp = spread_pts * point
        rows.append({
            "time": bar_t,
            "bid_open": p,
            "bid_high": round(p + 10 * point, digits),
            "bid_low": round(p - 5 * point, digits),
            "bid_close": p,
            "ask_open": round(p + sp, digits),
            "ask_high": round(p + sp + 10 * point, digits),
            "ask_low": round(p + sp - 5 * point, digits),
            "ask_close": round(p + sp, digits),
            "ticks": 20,
            "spread_close": spread_pts,
            "spread_max": spread_pts + 2.0,
            "spread_avg": spread_pts,
            "spread_n": 30,
            "backfill": False,
            "ask_rule": "live_avg",
            "ask_spread_pts": spread_pts,
            "ask_reference_n": 0,
            "ask_reference_sessions": 0,
            "point": point,
            "digits": digits,
            "recv_time": recv_t,
            "offset_s": 7200,
            "offset_from": "bar",
            "time_server": int(bar_t.timestamp()) + 7200,
        })
    return pd.DataFrame(rows)


class _FakeRemote(edge_cmd.Remote):
    def __init__(self, root: Path):
        self.root = root
        self.uploads: list[str] = []

    def _p(self, rel: str) -> Path:
        return self.root / rel

    def exists(self, rel: str) -> bool:
        return self._p(rel).exists()

    def mkdir(self, rel: str):
        self._p(rel).mkdir(parents=True, exist_ok=True)

    def upload(self, local: Path, rel: str):
        self.uploads.append(rel)
        self._p(rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, self._p(rel))

    def sha256(self, rel: str) -> str | None:
        return edge_cmd._sha256_file(self._p(rel)) if self._p(rel).is_file() else None

    def extract_zip(self, rel_zip: str, rel_dest: str):
        with zipfile.ZipFile(self._p(rel_zip)) as zf:
            zf.extractall(self._p(rel_dest))
        self._p(rel_zip).unlink()


# ── 1. 單品種指紋穩定性、validate 與跨品種活躍度隔離 ──────────────────────
def test_per_symbol_policy_fingerprint_stability_and_activity_isolation(tmp_path):
    base_pol = load_policy()
    base_sha = policy_sha256(base_pol)

    # _dynamic_symbols 驗證
    with pytest.raises(PolicyError):
        validate({**base_pol, "_dynamic_symbols": "USDJPY"})
    with pytest.raises(PolicyError):
        validate({**base_pol, "_dynamic_symbols": [123]})
    with pytest.raises(PolicyError):
        validate({**base_pol, "_dynamic_symbols": ["USDJPY"]})   # 不在 symbols 內

    # 無新增品種時原樣回傳
    same = expand_policy_symbols(base_pol, ["EURUSD", "XAUUSD"])
    assert same is base_pol
    assert policy_sha256(same) == base_sha

    exp_usdjpy = expand_policy_symbols(base_pol, ["EURUSD", "XAUUSD", "USDJPY"])
    exp_both = expand_policy_symbols(base_pol, ["EURUSD", "XAUUSD", "USDJPY", "GBPUSD"])
    exp_inc = expand_policy_symbols(exp_usdjpy, ["EURUSD", "XAUUSD", "USDJPY", "GBPUSD"])
    assert exp_usdjpy["_dynamic_symbols"] == ["USDJPY"]
    assert set(exp_both["_dynamic_symbols"]) == {"USDJPY", "GBPUSD"}
    assert exp_inc["_dynamic_symbols"] == ["USDJPY", "GBPUSD"]

    # _dynamic_symbols 屬於 RUNTIME_KEYS，單品種指紋不改動原 policy 字典
    snapshot_before = copy.deepcopy(exp_both)
    assert policy_sha256(exp_usdjpy, symbol="EURUSD") == base_sha
    assert policy_sha256(exp_usdjpy, symbol="XAUUSD") == base_sha
    assert policy_sha256(exp_both, symbol="EURUSD") == base_sha
    assert policy_sha256(exp_both, symbol="XAUUSD") == base_sha
    assert policy_sha256(exp_inc, symbol="EURUSD") == base_sha
    assert exp_both == snapshot_before

    # 某動態品種指紋不受其他動態品種開關或擴充順序影響
    usdjpy_sha = policy_sha256(exp_usdjpy, symbol="USDJPY")
    assert usdjpy_sha != base_sha
    assert policy_sha256(exp_both, symbol="USDJPY") == usdjpy_sha
    assert policy_sha256(exp_inc, symbol="USDJPY") == usdjpy_sha

    # MasterBuilder 產出行的 master_policy_sha256 與 status["policy_sha256"] 遵循單品種指紋
    t0 = pd.Timestamp("2026-12-16 10:00", tz="UTC")
    live = LiveStore(tmp_path / "live")
    live.write("windows-office", "EURUSD", _make_bars(t0, price=1.10000, digits=5, spread_pts=10.0))
    live.write("windows-office", "XAUUSD", _make_bars(t0, price=2650.00, digits=2, spread_pts=25.0))
    live.write("windows-office", "USDJPY", _make_bars(t0, price=153.100, digits=3, spread_pts=15.0))
    live.write("windows-office", "GBPUSD", _make_bars(t0, price=1.27000, digits=5, spread_pts=12.0))

    now = t0 + pd.Timedelta(minutes=10)
    merged_syms = collection.merged_symbols(BASE_SYMS)

    pol_base = {**base_pol, "start_utc": t0.isoformat()}
    pol_one = {**exp_usdjpy, "start_utc": t0.isoformat()}
    pol_two = {**exp_both, "start_utc": t0.isoformat()}

    expected_base_sha = policy_sha256(pol_base)
    expected_usdjpy_sha = policy_sha256(pol_one, symbol="USDJPY")

    b_base = MasterBuilder(live, MasterStore(tmp_path / "m_base"), BASE_SYMS, pol_base, clock=lambda: now)
    b_one = MasterBuilder(live, MasterStore(tmp_path / "m_one"), merged_syms, pol_one, clock=lambda: now)
    b_two = MasterBuilder(live, MasterStore(tmp_path / "m_two"), merged_syms, pol_two, clock=lambda: now)

    for sym in ("EURUSD", "XAUUSD"):
        st0 = b_base.advance(sym)
        st1 = b_one.advance(sym)
        st2 = b_two.advance(sym)
        assert st0["policy_sha256"] == expected_base_sha
        assert st1["policy_sha256"] == expected_base_sha
        assert st2["policy_sha256"] == expected_base_sha
        for b in (b_base, b_one, b_two):
            rows = b.store.read(sym, kinds=("bar",))
            assert len(rows) == 4
            assert (rows["master_policy_sha256"] == expected_base_sha).all()

    st_u1 = b_one.advance("USDJPY")
    st_u2 = b_two.advance("USDJPY")
    assert st_u1["policy_sha256"] == expected_usdjpy_sha
    assert st_u2["policy_sha256"] == expected_usdjpy_sha
    for b in (b_one, b_two):
        rows = b.store.read("USDJPY", kinds=("bar",))
        assert len(rows) == 4
        assert (rows["master_policy_sha256"] == expected_usdjpy_sha).all()

    # 跨品種 activity 隔離：GBPUSD 的活動不滲入 EURUSD 或 USDJPY 的 tapes()
    live_iso = LiveStore(tmp_path / "live_iso")
    live_iso.write("windows-office", "GBPUSD", _make_bars(t0, price=1.27000, digits=5, spread_pts=12.0))
    b_iso = MasterBuilder(live_iso, MasterStore(tmp_path / "m_iso"), merged_syms, pol_two, clock=lambda: now)
    eur_tapes = {tp.source: tp for tp in b_iso.tapes("EURUSD", t0 - pd.Timedelta(minutes=5))}
    usdjpy_tapes = {tp.source: tp for tp in b_iso.tapes("USDJPY", t0 - pd.Timedelta(minutes=5))}
    gbp_tapes = {tp.source: tp for tp in b_iso.tapes("GBPUSD", t0 - pd.Timedelta(minutes=5))}
    assert len(eur_tapes["windows-office"].activity) == 0
    assert len(usdjpy_tapes["windows-office"].activity) == 0
    assert len(gbp_tapes["windows-office"].activity) == 4   # GBPUSD 保留自身 frame 的 recv_time


# ── 2. 落後寫入 behind=True / note 後，追平自動清理過期 note ──────────────
def test_builder_clears_stale_behind_note_after_catchup(tmp_path):
    t0 = pd.Timestamp("2026-12-16 10:00", tz="UTC")
    pol = {**load_policy(), "start_utc": t0.isoformat()}
    live = LiveStore(tmp_path / "live")
    live.write("windows-office", "EURUSD", _make_bars(t0, n=3, price=1.10000, digits=5))
    store = MasterStore(tmp_path / "master")
    builder = MasterBuilder(live, store, BASE_SYMS, pol, clock=lambda: t0 + pd.Timedelta(days=10))

    # 先以 max_catchup=4d 觸發 behind=True 與 note
    st_behind = builder.advance("EURUSD", max_catchup=pd.Timedelta(days=4))
    assert st_behind["behind"] is True
    assert "落後太多" in st_behind["note"]
    assert "note" in builder.read_status("EURUSD")

    # 正常推進（不設 max_catchup，或已追平到 5 分鐘後）應清掉過期 note
    st_ok = builder.advance("EURUSD", now=t0 + pd.Timedelta(minutes=5))
    assert st_ok["behind"] is False
    assert "note" not in st_ok
    persisted = builder.read_status("EURUSD")
    assert persisted["behind"] is False
    assert "note" not in persisted


# ── 3. 無 settings.yaml 且未設 FX_DATA_DIR 的 Windows 工作站端 E2 組裝 ──────
def test_workstation_without_settings_yaml_loads_edge_live_collection(tmp_path, monkeypatch):
    edge_root = tmp_path / "edge"
    edge_live = edge_root / "live"
    edge_state = edge_root / "state" / "bridge_status.json"
    edge_master = edge_root / "master"
    edge_col = edge_state.parent / "live_collection.json"
    edge_state.parent.mkdir(parents=True, exist_ok=True)
    edge_state.write_text(json.dumps({"sources": {}}), encoding="utf-8")

    # 模擬沒有 config/settings.yaml 且沒有 FX_DATA_DIR / FX_MASTER_POLICY
    monkeypatch.delenv("FX_DATA_DIR", raising=False)
    monkeypatch.delenv("FX_MASTER_POLICY", raising=False)
    monkeypatch.delenv("FX_MASTER_DIR", raising=False)
    orig_load = config._load

    def _no_settings(name: str):
        if name == "settings.yaml":
            raise FileNotFoundError(name)
        return orig_load(name)

    monkeypatch.setattr(config, "_load", _no_settings)

    # 尚未有 live_collection.json 時，apply_live_collection / build_feed 均不報 FileNotFoundError
    base_pol = load_policy()
    assert apply_live_collection(base_pol, state_file=edge_state, settings={}) is base_pol

    # 工作站收到 follow.py 落盤的 <edge_root>/state/live_collection.json（開啟 GBPUSD）
    collection.set_symbol(tmp_path / "unused", "GBPUSD", enabled=True, path=edge_col)
    feed = compose.build_feed({}, edge_live, edge_state, routes={}, master_root=edge_master)
    assert isinstance(feed.live, MasterLiveStore)
    assert feed.live.store.root == edge_master
    assert feed.live.served("windows-office", "GBPUSD") is True
    assert "GBPUSD" in feed.symbols
    assert "GBPUSD" in feed.live.inner.symbols
    assert "GBPUSD" in feed.live.builder.symbols


def test_fx_next_market_feed_expands_symbols_from_live_collection(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    live_dir = tmp_path / "live"
    state_file = tmp_path / "state" / "bridge_status.json"
    master_dir_path = tmp_path / "master"
    collection.set_symbol(data_dir, "GBPUSD", enabled=True)

    monkeypatch.delenv("FX_MASTER_POLICY", raising=False)
    monkeypatch.delenv("FX_MASTER_DIR", raising=False)
    monkeypatch.delenv("FX_LIVE_DIR", raising=False)
    monkeypatch.delenv("FX_BRIDGE_STATE", raising=False)
    monkeypatch.setenv("FX_DATA_DIR", str(data_dir))
    settings = {
        "data_dir": str(data_dir),
        "bridge": {"live_dir": str(live_dir), "state_file": str(state_file)},
        "master": {"dir": str(master_dir_path)},
        "shadow": {"closures": []},
    }
    mf = MarketFeed.from_settings(settings)
    assert isinstance(mf.live, MasterLiveStore)
    assert mf.live.served("windows-office", "GBPUSD") is True
    assert "GBPUSD" in mf.symbols
    assert "GBPUSD" in mf.live.inner.symbols


# ── 4. fx master CLI 與 MasterLiveStore 對齊 ＋ 關閉採集後 --symbol --replay ─
def test_master_cli_aligns_with_adapter_and_replays_disabled_symbol(tmp_path, monkeypatch, capsys):
    t0 = pd.Timestamp("2026-12-16 10:00", tz="UTC")
    data_dir = tmp_path / "data"
    live_dir = tmp_path / "live"
    state_file = tmp_path / "bridge" / "status.json"
    master_dir_path = tmp_path / "master"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"sources": {}}), encoding="utf-8")

    # 準備可調 start_utc 的預設政策檔並 monkeypatch POLICY_PATH（不設 FX_MASTER_POLICY）
    base_pol = load_policy()
    base_pol["start_utc"] = t0.isoformat()
    pol_file = tmp_path / "master_bars.yaml"
    pol_file.write_text(yaml.safe_dump(base_pol, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(master_policy, "POLICY_PATH", pol_file)
    monkeypatch.delenv("FX_MASTER_POLICY", raising=False)
    monkeypatch.delenv("FX_MASTER_DIR", raising=False)
    monkeypatch.delenv("FX_LIVE_DIR", raising=False)
    monkeypatch.delenv("FX_BRIDGE_STATE", raising=False)

    settings = {
        "data_dir": str(data_dir),
        "bridge": {"live_dir": str(live_dir), "state_file": str(state_file)},
        "master": {"dir": str(master_dir_path)},
    }
    monkeypatch.setattr(config, "settings", lambda: settings)

    # 啟用 USDJPY，寫入 EURUSD 與 USDJPY 實時 M1
    collection.set_symbol(data_dir, "USDJPY", enabled=True)
    live = LiveStore(live_dir)
    live.write("windows-office", "EURUSD", _make_bars(t0, n=4, price=1.10000, digits=5, spread_pts=10.0))
    live.write("windows-office", "USDJPY", _make_bars(t0, n=4, price=153.100, digits=3, spread_pts=15.0))

    # _context 與 MasterLiveStore 的政策、品種、單品種指紋完全一致
    ctx = master_cli._context(Namespace(live_dir=None, state_file=None, master_dir=None, policy=None, symbol=None))
    wrapped, _ = wrap(
        ContinuousLiveStore(live, BASE_SYMS, {}),
        BrokerEmpty(state_file),
        live,
        BASE_SYMS,
        settings=settings,
    )
    assert isinstance(wrapped, MasterLiveStore)
    assert ctx["policy"]["symbols"] == wrapped.policy["symbols"]
    assert set(ctx["symbols"]) == set(wrapped.builder.symbols)
    for sym in ("EURUSD", "XAUUSD", "USDJPY"):
        assert ctx["builder"].policy_sha_for(sym) == wrapped.builder.policy_sha_for(sym)

    # fx master build / status / verify --replay
    now_iso = (t0 + pd.Timedelta(minutes=10)).isoformat()
    master_cli.command(Namespace(
        master_action="build", live_dir=None, state_file=None, master_dir=None, policy=None,
        symbol=None, now=now_iso, loop=False, poll_seconds=5.0,
    ))
    capsys.readouterr()

    master_cli.command(Namespace(
        master_action="status", live_dir=None, state_file=None, master_dir=None, policy=None,
    ))
    status_out = json.loads(capsys.readouterr().out)
    assert "USDJPY" in status_out
    assert status_out["USDJPY"]["policy_sha256"] == wrapped.builder.policy_sha_for("USDJPY")
    assert status_out["EURUSD"]["policy_sha256"] == wrapped.builder.policy_sha_for("EURUSD")

    master_cli.command(Namespace(
        master_action="verify", live_dir=None, state_file=None, master_dir=None, policy=None,
        symbol=None, replay=True,
    ))
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["EURUSD"]["chain"]["ok"] is True
    assert verify_out["USDJPY"]["chain"]["ok"] is True
    assert verify_out["USDJPY"]["replay"]["only_published"] == 0
    assert verify_out["USDJPY"]["replay"]["only_replayed"] == 0
    assert all(v["count"] == 0 for v in verify_out["USDJPY"]["replay"]["differences"].values())

    # 關掉 USDJPY 採集後，顯式指定 --symbol USDJPY --replay 仍可重放零差異
    collection.set_symbol(data_dir, "USDJPY", enabled=False)
    master_cli.command(Namespace(
        master_action="verify", live_dir=None, state_file=None, master_dir=None, policy=None,
        symbol=["USDJPY"], replay=True,
    ))
    replay_after_off = json.loads(capsys.readouterr().out)
    assert list(replay_after_off.keys()) == ["USDJPY"]
    assert replay_after_off["USDJPY"]["chain"]["ok"] is True
    assert replay_after_off["USDJPY"]["replay"]["published"] > 0
    assert replay_after_off["USDJPY"]["replay"]["only_published"] == 0
    assert replay_after_off["USDJPY"]["replay"]["only_replayed"] == 0
    assert all(v["count"] == 0 for v in replay_after_off["USDJPY"]["replay"]["differences"].values())


# ── 5. seed_master 包含動態啟用品種 ───────────────────────────────────────
def test_seed_master_includes_dynamically_enabled_symbols(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    collection.set_symbol(data_dir, "USDJPY", enabled=True)
    monkeypatch.setenv("FX_DATA_DIR", str(data_dir))
    monkeypatch.delenv("FX_MASTER_POLICY", raising=False)

    master_root = tmp_path / "master"
    for sym in ("EURUSD", "XAUUSD", "USDJPY"):
        day_dir = master_root / sym / "m1" / "day"
        day_dir.mkdir(parents=True)
        (day_dir / "2026-12-16.parquet").write_bytes(b"pq-" + sym.encode())
        (master_root / sym / "status.json").write_text('{"frontier":"2026-12-16T10:03:00+00:00"}', encoding="utf-8")

    remote = _FakeRemote(tmp_path / "ws")
    sent = edge_cmd.seed_master(remote, master_root=master_root, out=lambda *_: None)
    assert sent == ["EURUSD", "XAUUSD", "USDJPY"]
    assert remote.exists(f"{edge_cmd.EDGE_MASTER}/USDJPY/status.json")
    assert (tmp_path / "ws" / edge_cmd.EDGE_MASTER / "USDJPY" / "m1" / "day" / "2026-12-16.parquet").read_bytes() == b"pq-USDJPY"
