"""E2 共用行情組裝：與 Mac `fx shadow run` 組出的物件型別／包裝層次一致；主 K 線庫可指到工作站；
工作站 import 鏈不碰 fcntl（也不需要 settings.yaml）；主 K 線鎖跨平台後 POSIX 行為不變。"""
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from fx.data import config
from fx.master.adapters import MasterBrokerEmpty, MasterLiveStore
from fx.master.store import MasterStore
from fx.shadow import cli
from fx.shadow.compose import build_feed
from fx.shadow.feed import ContinuousLiveStore
from fx.shadow.runner import BrokerEmpty

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "config" / "master_bars.yaml"


def _layers(obj):
    out = []
    while obj is not None:
        out.append(type(obj))
        obj = getattr(obj, "inner", None) if not isinstance(obj, ContinuousLiveStore) else obj.live
    return out


@pytest.mark.parametrize("shadow", [
    {"closures": [], "incremental_bars": False, "incremental_bars_audit_every": 0},
    {"closures": [{"source": "sim", "symbol": "EURUSD", "start": "2026-12-24T22:00:00Z",
                   "end": "2026-12-26T22:00:00Z"}], "incremental_bars": True, "incremental_bars_audit_every": 7},
])
def test_same_settings_same_objects_as_cli_run(tmp_path, monkeypatch, shadow):
    settings = {"bridge": {"state_file": str(tmp_path / "state.json"), "live_dir": str(tmp_path / "live"),
                           "live_max_delay_s": 240},
                "shadow": {"directory": str(tmp_path / "shadow"), **shadow}}
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.setattr(cli, "journal_root", lambda _s: tmp_path / "shadow")
    monkeypatch.setattr(cli, "load_hosts", lambda _s: {})
    monkeypatch.delenv("FX_BRIDGE_STATE", raising=False)
    monkeypatch.delenv("FX_LIVE_DIR", raising=False)
    seen = {}
    monkeypatch.setattr(cli, "_run", lambda _root, live, **kw: seen.update(kw, live=live) or 0)
    cli.command(Namespace(shadow_action="run", once=True, poll_seconds=5))

    feed = build_feed(settings, tmp_path / "live", tmp_path / "state.json")
    assert _layers(feed.live) == _layers(seen["live"])
    assert _layers(feed.broker_empty) == _layers(seen["broker_empty"])
    if POLICY.is_file():     # 倉庫的主 K 線政策開著 build_in_readers ⟹ 兩邊都包了主 K 線
        assert _layers(feed.live) == [MasterLiveStore, ContinuousLiveStore, type(feed.raw_live)]
        assert _layers(feed.broker_empty) == [MasterBrokerEmpty, BrokerEmpty]
        assert feed.live.store.root == seen["live"].store.root
        assert feed.live.policy == seen["live"].policy
        assert (feed.live.builder is None) == (seen["live"].builder is None)
    inner_cli = seen["live"].inner if isinstance(seen["live"], MasterLiveStore) else seen["live"]
    inner_new = feed.live.inner if isinstance(feed.live, MasterLiveStore) else feed.live
    assert inner_new.routes == inner_cli.routes and inner_new.symbols == inner_cli.symbols
    assert inner_new.live.root == inner_cli.live.root == tmp_path / "live"
    be_cli = getattr(seen["broker_empty"], "inner", seen["broker_empty"])
    be_new = getattr(feed.broker_empty, "inner", feed.broker_empty)
    assert be_new.path == be_cli.path == tmp_path / "state.json"
    for key in ("closures", "delay_s", "incremental_bars", "incremental_bars_audit_every"):
        assert getattr(feed, key) == seen[key], key
    assert feed.delay_s == 240.0
    assert feed.pipeline_kwargs() == {k: seen[k] if k != "broker_empty" else feed.broker_empty for k in (
        "closures", "delay_s", "broker_empty", "incremental_bars", "incremental_bars_audit_every")}


def test_rejects_bad_delay_like_cli(tmp_path):
    with pytest.raises(ValueError):
        build_feed({"bridge": {"live_max_delay_s": -1}}, tmp_path / "live", tmp_path / "s.json")
    with pytest.raises(ValueError):
        build_feed({"shadow": {"incremental_bars": "yes"}}, tmp_path / "live", tmp_path / "s.json")


@pytest.mark.skipif(not POLICY.is_file(), reason="倉庫沒有主 K 線政策")
def test_master_root_points_master_store_at_edge_root(tmp_path, monkeypatch):
    monkeypatch.delenv("FX_MASTER_DIR", raising=False)
    edge_master = tmp_path / "edge" / "master"
    feed = build_feed({}, tmp_path / "live", tmp_path / "s.json", master_root=edge_master, routes={})
    assert isinstance(feed.live, MasterLiveStore) and feed.live.store.root == edge_master
    assert feed.broker_empty.store.root == edge_master


def test_no_master_policy_means_unwrapped(tmp_path):
    feed = build_feed({}, tmp_path / "live", tmp_path / "s.json", routes={},
                      policy_path=tmp_path / "missing.yaml")
    assert type(feed.live) is ContinuousLiveStore and type(feed.broker_empty) is BrokerEmpty


BLOCK = "import sys; sys.modules['fcntl'] = None; sys.modules['termios'] = None; "


def _py(code: str):
    return subprocess.run([sys.executable, "-c", BLOCK + code], cwd=ROOT / "src", capture_output=True,
                          text=True, timeout=180)


def test_workstation_import_chain_has_no_fcntl():
    r = _py("import fx.edge.shadow_lane, fx.edge.publisher, fx.shadow.compose, fx.edge.cli, fx.edge.runner; "
            "import fx.master.store, fx.master.adapters, fx.shadow.runner, fx.shadow.feed, fx.shadow.journal; "
            "print('ok')")
    assert r.returncode == 0 and "ok" in r.stdout, r.stderr


def test_workstation_imports_without_settings_yaml(tmp_path):
    """工作站上沒有 config/settings.yaml：影子進程 import 得動，build_feed 前補上 FX_DATA_DIR 就能組行情。"""
    code = (
        "import os; os.environ.pop('FX_DATA_DIR', None); import fx.data.config as c; orig = c._load\n"
        "def _load(name):\n"
        "    if name == 'settings.yaml': raise FileNotFoundError(name)\n"
        "    return orig(name)\n"
        "c._load = _load\n"
        "from pathlib import Path\n"
        "import fx.edge.shadow_lane as L, fx.edge.publisher, fx.shadow.compose\n"
        f"L.ensure_data_dir_env(Path(r'{tmp_path}'), Path(r'{tmp_path / 'edge'}'))\n"
        "assert os.environ['FX_DATA_DIR'] == str(Path(r'" + str(tmp_path / 'edge') + "') / 'data')\n"
        "from fx.shadow.compose import build_feed\n"
        f"f = build_feed({{}}, Path(r'{tmp_path / 'live'}'), Path(r'{tmp_path / 's.json'}'), "
        f"master_root=Path(r'{tmp_path / 'edge' / 'master'}'))\n"
        "print('ok', type(f.live).__name__)\n")
    r = _py(code)
    assert r.returncode == 0 and "ok" in r.stdout, r.stderr


def test_master_lock_posix_semantics_unchanged(tmp_path):
    store = MasterStore(tmp_path)
    with store.lock("EURUSD", blocking=False) as held:
        assert held is True
        other = MasterStore(tmp_path)                  # 另一個開檔（flock 以開檔為單位）
        with other.lock("EURUSD", blocking=False) as again:
            assert again is False
    with MasterStore(tmp_path).lock("EURUSD") as held:  # 釋放後可再拿（阻塞版）
        assert held is True


def test_master_lock_windows_branch_with_fake_msvcrt(tmp_path, monkeypatch):
    """Windows 分支：非阻塞拿不到 ⟹ False；阻塞版重試直到拿到。用假的 msvcrt 驗控制流程。"""
    import types

    from fx.master import store as store_mod
    state = {"held": False, "fail_times": 0, "calls": []}

    def locking(fd, mode, n):
        state["calls"].append(mode)
        if mode == 1:          # LK_UNLCK
            state["held"] = False
            return
        if state["held"] or state["fail_times"] > 0:
            state["fail_times"] = max(0, state["fail_times"] - 1)
            raise OSError(36, "locked")
        state["held"] = True
    fake = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=1, locking=locking)
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(store_mod, "_IS_NT", True)
    monkeypatch.setattr(store_mod, "_WIN_LOCK_RETRY_S", 0)
    s = MasterStore(tmp_path)
    with s.lock("EURUSD", blocking=False) as held:
        assert held is True
        with MasterStore(tmp_path).lock("EURUSD", blocking=False) as again:
            assert again is False
    assert state["held"] is False
    state["fail_times"] = 3
    with s.lock("EURUSD") as held:
        assert held is True
    assert state["calls"].count(2) >= 4 + 2
