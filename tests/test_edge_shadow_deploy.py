"""E2 部署：推送清單涵蓋影子進程的行情組裝要讀的設定；覆寫檔帶 edge.shadow 與 shadow 段（closures／增量），
工作站用覆寫檔就能讀到；不連線。"""
import sys
from pathlib import Path

import yaml

from fx.edge import settings as edge_settings
from fx.edge.settings import EdgeConfig
from fx.shadow.hosts import Host

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import deploy_edge  # noqa: E402

ST_MAC = {"edge": {"root": ".edge", "mt4_port": 80, "status_port": 8795,
                   "shadow": {"enabled": True, "poll_seconds": 5, "publish_every_s": 3},
                   "pull": {"hosts": {"windows-office": {}}}},
          "bridge": {"symbol_map": {"EURUSD": "EURUSD"}, "live_max_delay_s": 180, "token_file": "x.token"},
          "shadow": {"incremental_bars": True, "incremental_bars_audit_every": 5, "closures": [],
                     "workers": {"windows-office": {"host": "10.0.0.9", "user": "fxoffice"}},
                     "home_network": {"vpn_host": "10.1.1.1"}, "source_digits": {}}}


def _host(tmp_path):
    return Host(id="windows-office", host="10.0.0.9", user="fxoffice", identity_file=tmp_path / "id",
                known_hosts_file=tmp_path / "kh", python=r"runtime\python.exe", remote_root=".fx-shadow-worker",
                remote_home="C:/Users/fxoffice", port=22)


def test_static_files_cover_feed_configs():
    rels = {rel for _, rel in deploy_edge.static_files()}
    assert {"config/master_bars.yaml", "config/shadow_feed_merge.yaml", "config/real03_gap_spread_v2.yaml",
            "config/symbols.yaml"} <= rels
    for local, _ in deploy_edge.static_files():
        assert local.is_file(), local


def test_override_carries_shadow_sections_without_hosts(tmp_path, monkeypatch):
    text = deploy_edge.override_text(_host(tmp_path), ST_MAC)
    d = yaml.safe_load(text)
    assert d["edge"]["shadow"] == {"enabled": True, "poll_seconds": 5, "publish_every_s": 3}
    assert d["shadow"] == {"incremental_bars": True, "incremental_bars_audit_every": 5, "closures": []}
    assert "10.0.0.9" not in text and "10.1.1.1" not in text and "workers" not in text   # 主機資訊不外流
    assert d["bridge"]["live_max_delay_s"] == 180
    # 工作站上沒有 settings.yaml：只靠覆寫檔，影子設定也讀得到
    over = tmp_path / "edge.local.yaml"
    over.write_text(text, encoding="utf-8")
    monkeypatch.setenv("FX_EDGE_CONFIG", str(over))
    st = edge_settings.merged_settings({}, tmp_path)
    assert st["shadow"]["incremental_bars"] is True and st["bridge"]["live_max_delay_s"] == 180
    c = EdgeConfig.from_settings(st, tmp_path)
    assert c.shadow_enabled is True and c.shadow_poll_seconds == 5.0
