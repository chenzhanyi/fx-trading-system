"""S2 regression tests: workstation master-bar alignment for shadow enroll, offnetwork, projection and placement."""
from __future__ import annotations

import copy
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from fx.bridge import collection
from fx.data import config
from fx.edge import shadow_resources as resources
from fx.edge.outbox import atomic_write_json, iso
from fx.edge.settings import EdgeConfig
from fx.master.policy import apply_live_collection, load_policy, policy_sha256
from fx.shadow import enroll, placement, placement_sampler as sampler
from fx.shadow.journal import Journal
from fx.shadow.runner import journals
from fx.stratgen.sheet import file_sha256, sheet_sha256
from fx.web import offnetwork, projection_shadow
from fx.web.server import Server


def _make_strategy(root: Path, code: str = "alpha", *, version: int = 1, symbol: str = "EURUSD") -> Path:
    d = root / code
    d.mkdir(parents=True, exist_ok=True)
    sheet = d / "規則單.md"
    sheet.write_text(
        f"# {code}\n\n## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n| 品種 | {symbol} |\n| 判定週期 | M1 |\n",
        encoding="utf-8",
    )
    code_file = d / "strategy.py"
    code_file.write_text(
        "from fx.backtest import Open\nDEFAULTS = {}\nclass Strategy:\n    def on_bar(self, ctx): return None\n",
        encoding="utf-8",
    )
    cur = {
        "version": version,
        "frozen_at": "2024-07-10T09:59:00Z",
        "sheet_sha256": sheet_sha256(sheet),
        "code_sha256": file_sha256(code_file),
    }
    (d / "凍結.json").write_text(json.dumps({"code": code, "current": cur}), encoding="utf-8")
    (d / "篩選記錄.json").write_text(
        json.dumps(
            {
                "code": code,
                "version": version,
                "sheet_sha256": cur["sheet_sha256"],
                "code_sha256": cur["code_sha256"],
                "passed": True,
                "stopped_at": None,
                "screened_at": "2026-12-18T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    return d


def _checkpoint(journal: Journal) -> None:
    db = sqlite3.connect(journal.path)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()


def _projection_app(tmp_path: Path, *, closed: bool = False):
    runs = tmp_path / "runs"
    operations = runs / "_operations"
    operations.mkdir(parents=True)
    (operations / "admission.json").write_text(
        json.dumps(
            {
                "schema": "fx-operation-admission-v1",
                "closed": closed,
                "closed_at": "2026-12-18T00:02:00Z" if closed else None,
                "released_at": "2026-12-18T00:02:00Z" if not closed else None,
            }
        ),
        encoding="utf-8",
    )
    return SimpleNamespace(shadow_root=tmp_path / "shadow", runs_dir=runs, registry={})


def test_real_settings_workstation_defaults_and_auto_enroll_master_priority_fallback(tmp_path, monkeypatch):
    cfg = config.settings()
    shadow_cfg = cfg["shadow"]
    assert shadow_cfg["auto_enroll"]["sources"] == {"EURUSD": "windows-office", "XAUUSD": "windows-office"}
    assert shadow_cfg["home_network"]["worker_id"] == "windows-mt4"
    assert shadow_cfg["home_network"]["source"] == "windows-mt4"
    assert shadow_cfg["source_digits"]["windows-office"] == {"EURUSD": 5, "XAUUSD": 2}
    assert shadow_cfg["source_digits"]["windows-mt4"] == {"EURUSD": 5, "XAUUSD": 2}
    assert "fxcm-usdreal03" in shadow_cfg["source_digits"]
    assert "fxcm-usdreal03-i-af33c7706d24" in shadow_cfg["source_digits"]
    assert "fxcm-usddemo02" in shadow_cfg["source_digits"]

    # Only windows-mt4 is online (legacy fxcm-usddemo02 hidden; windows-office offline).
    view = {
        "sources": [
            {
                "id": "windows-office",
                "workstation": "windows-office",
                "state": "offline",
                "symbols": [],
            },
            {
                "id": "windows-mt4",
                "workstation": "windows-mt4",
                "state": "online",
                "symbols": [{"symbol": "EURUSD", "last_bar": "2026-12-18T08:00:00Z"}],
            },
        ]
    }
    assert enroll.live_symbol_ok(view, "windows-office", "EURUSD") is True
    assert enroll.live_symbol_ok(view, "fxcm-usddemo02", "EURUSD") is True
    assert enroll.live_symbol_ok(view, "demo", "EURUSD") is False
    assert enroll.live_symbol_ok(view, "matched-feed", "EURUSD") is False
    assert enroll.live_symbol_ok(view, "windows-office", "XAUUSD") is False

    strategies = tmp_path / "strategies"
    _make_strategy(strategies, "alpha", version=1, symbol="EURUSD")
    root = tmp_path / "shadow"
    monkeypatch.setattr(enroll, "second_round_gate", lambda code, version: (True, "第二輪保留段驗證通過"))

    out = enroll.scan(
        root,
        strategies,
        cfg,
        config.symbols(),
        inventory=[],
        hosts={},
        bridge_view=lambda: view,
        screen_lock_dir=None,
    )
    pid = enroll.pipeline_id("alpha", 1, "EURUSD")
    assert out["auto"] == [pid]
    saved = {j.directory.name: j.info()[0] for j in journals(root)}[pid]
    assert saved["source"] == "windows-office"
    assert saved["spec"]["digits"] == 5


def test_offnetwork_visibility_and_pipeline_offline_support_windows_mt4_and_legacy_demo(tmp_path, monkeypatch):
    monkeypatch.setenv("FX_SHADOW_DIR", str(tmp_path / "shadow"))
    now_iso = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(offnetwork, "default_route_ipv4", lambda: "172.20.10.2")

    # Create both windows-mt4 and legacy fxcm-usddemo02 pipelines plus an office pipeline.
    for name, src in (("mt4-pipe", "windows-mt4"), ("demo-pipe", "fxcm-usddemo02"), ("office-pipe", "windows-office")):
        j = Journal(tmp_path / "shadow" / name)
        j.create(
            {"id": name, "strategy": "s", "version": 1, "source": src, "symbol": "EURUSD", "timeframe": "M1"},
            b"strategy",
        )
        j.set_status({"state": "current", "as_of": now_iso})

    srv = Server.__new__(Server)
    srv.shadow_workers = SimpleNamespace(
        cached=lambda hosts: [{"id": "windows-mt4", "state": "offline", "error": "ssh_failed", "last_checked": now_iso}]
    )
    srv.console = SimpleNamespace(
        bridge_view=lambda: {
            "sources": [
                {
                    "id": "windows-mt4",
                    "workstation": "windows-mt4",
                    "state": "offline",
                    "age_s": 3600,
                    "last_heartbeat": "2026-12-18T06:45:00+00:00",
                    "symbols": [],
                }
            ]
        }
    )

    offline_vis = srv.offnetwork_visibility()
    assert offline_vis["offnetwork"] is True
    assert offline_vis["state"] == "offline"
    assert {row["id"] for row in offline_vis["stopped_pipelines"]} == {"mt4-pipe", "demo-pipe"}

    # When home workstation and bridge source are online, state must be not_offnetwork.
    srv.shadow_workers = SimpleNamespace(
        cached=lambda hosts: [{"id": "windows-mt4", "state": "ready", "error": None, "last_checked": now_iso}]
    )
    srv.console = SimpleNamespace(
        bridge_view=lambda: {
            "sources": [
                {
                    "id": "windows-mt4",
                    "workstation": "windows-mt4",
                    "state": "online",
                    "age_s": 5,
                    "last_heartbeat": now_iso,
                    "symbols": [],
                }
            ]
        }
    )
    online_vis = srv.offnetwork_visibility()
    assert online_vis["offnetwork"] is False
    assert online_vis["state"] == "not_offnetwork"

    # Direct pipeline_is_offline checks for both home sources and fresh non-home live bar exemption.
    now_ts = 1_800_000_000.0
    vis_base = {"offnetwork": True, "now": now_ts, "feed_fresh_s": 180}
    assert offnetwork.pipeline_is_offline({"source": "windows-mt4"}, vis_base) is True
    assert offnetwork.pipeline_is_offline({"source": "fxcm-usddemo02"}, vis_base) is True
    assert offnetwork.pipeline_is_offline({"source": "windows-office"}, vis_base) is False

    # A fresh bar from windows-office keeps a home pipeline visible, while a bar from windows-mt4 does not.
    fresh_office = {
        **vis_base,
        "pipeline_status": {
            "last_bar_source": "windows-office",
            "last_bar_backfill": False,
            "last_bar_time": datetime.fromtimestamp(now_ts - 61, timezone.utc).isoformat(),
        },
    }
    assert offnetwork.pipeline_is_offline({"source": "windows-mt4"}, fresh_office) is False
    assert offnetwork.pipeline_is_offline({"source": "fxcm-usddemo02"}, fresh_office) is False

    fresh_home = {
        **vis_base,
        "pipeline_status": {
            "last_bar_source": "windows-mt4",
            "last_bar_backfill": False,
            "last_bar_time": datetime.fromtimestamp(now_ts - 61, timezone.utc).isoformat(),
        },
    }
    assert offnetwork.pipeline_is_offline({"source": "fxcm-usddemo02"}, fresh_home) is True


def test_projection_shadow_maps_workstation_sources_to_primary_and_backup_failover(tmp_path):
    app = _projection_app(tmp_path, closed=False)
    for pid, last_src in (("pipe-primary", "windows-office"), ("pipe-backup", "windows-mt4")):
        j = Journal(app.shadow_root / pid)
        j.create(
            {"id": pid, "strategy": "sample", "version": 1, "source": "windows-office", "symbol": "EURUSD", "timeframe": "M1"},
            b"strategy",
        )
        j.set_status(
            {
                "state": "current",
                "as_of": "2026-12-18T00:11:00Z",
                "last_bar_time": "2026-12-18T00:10:00Z",
                "last_bar_source": last_src,
            }
        )
        _checkpoint(j)

    result = projection_shadow.shadow(app, now="2026-12-18T00:12:00Z")
    by_id = {row["id"]: row for row in result["pipelines"]}

    assert by_id["pipe-primary"]["failover"]["enabled"] is True
    assert by_id["pipe-primary"]["failover"]["primary"] == "fxcm-usdreal03"
    assert by_id["pipe-primary"]["failover"]["backup"] == "fxcm-usddemo02"
    assert by_id["pipe-primary"]["failover"]["state"] == "primary"

    assert by_id["pipe-backup"]["failover"]["enabled"] is True
    assert by_id["pipe-backup"]["failover"]["primary"] == "fxcm-usdreal03"
    assert by_id["pipe-backup"]["failover"]["backup"] == "fxcm-usddemo02"
    assert by_id["pipe-backup"]["failover"]["state"] == "backup"


def test_placement_sampler_and_market_match_per_symbol_sha_and_served_sources_with_gbpusd(tmp_path, monkeypatch):
    monkeypatch.delenv("FX_MASTER_POLICY", raising=False)
    data_dir = tmp_path / "data"
    collection.set_symbol(data_dir, "GBPUSD", enabled=True)

    base_policy = load_policy()
    base_eurusd_sha = policy_sha256(base_policy, symbol="EURUSD")
    assert base_eurusd_sha == policy_sha256(base_policy)

    cfg = copy.deepcopy(config.settings())
    cfg["data_dir"] = str(data_dir)
    root = tmp_path / "shadow"
    strategies = tmp_path / "strategies"
    strategies.mkdir()

    j = Journal(root / "pipe-eu")
    j.create(
        {
            "id": "pipe-eu",
            "strategy": "alpha",
            "version": 1,
            "source": "windows-office",
            "symbol": "EURUSD",
            "timeframe": "M5",
            "warmup_days": 1,
            "code_sha256": "b" * 64,
            "sheet_sha256": "c" * 64,
            "deps_sha256": "a" * 64,
        },
        b"strategy",
    )
    j.set_status({"state": "current"})

    ctx, _, _, _ = sampler.candidates(root, strategies, cfg, config.symbols(), ["windows-office"])
    cand = next(c for c in ctx["candidates"] if c["pipeline"] == "pipe-eu")
    assert cand["quote_kind"] == "master"
    assert cand["policy_sha256"] == base_eurusd_sha
    assert set(cand["served_sources"]) >= {"fxcm-usdreal03", "windows-office"}

    # Workstation not yet upgraded still reports source="fxcm-usdreal03", kind="master" with base EURUSD policy SHA.
    now = int(placement.epoch("2026-12-18T10:00:00Z"))
    expected = now - 60
    sample = {
        "at": now,
        "placement": {
            "quotes": [
                {
                    "source": "fxcm-usdreal03",
                    "symbol": "EURUSD",
                    "kind": "master",
                    "policy": base_eurusd_sha,
                    "bar": iso(expected),
                    "at": iso(now),
                    "gaps": 0,
                }
            ]
        },
    }
    pcfg = placement.policy()
    assert placement._market(sample, cand, expected, pcfg) is True

    # Non-master candidates must keep strict source matching.
    non_master = {**cand, "quote_kind": "source", "policy_sha256": None}
    non_master_sample = {
        "at": now,
        "placement": {
            "quotes": [
                {
                    "source": "fxcm-usdreal03",
                    "symbol": "EURUSD",
                    "kind": "source",
                    "bar": iso(expected),
                    "at": iso(now),
                    "gaps": 0,
                }
            ]
        },
    }
    assert placement._market(non_master_sample, non_master, expected, pcfg) is False

    # Edge observation() picks up dynamically enabled GBPUSD from live_collection.json next to bridge_state.
    edge_cfg = EdgeConfig(tmp_path / "edge", shadow_enabled=True)
    monkeypatch.setattr(EdgeConfig, "from_settings", lambda *a: edge_cfg)
    monkeypatch.setattr("fx.edge.settings.merged_settings", lambda **k: {})
    monkeypatch.setattr(resources, "cpu_ticks", lambda: [10, 100])
    collection.set_symbol(data_dir, "GBPUSD", enabled=True, path=edge_cfg.bridge_state.parent / "live_collection.json")
    atomic_write_json(
        edge_cfg.status_file,
        {
            "now": iso(now),
            "code_sha": "abc",
            "disk_free_mib": 25000,
            "shadow": {"lane": {"now": iso(now)}, "publisher": {"last_run_at": iso(now)}, "outbox_chain_ok": True},
            "sources": [],
        },
    )
    gbp_sha = policy_sha256(
        apply_live_collection(load_policy(), state_file=edge_cfg.bridge_state),
        symbol="GBPUSD",
    )
    atomic_write_json(
        edge_cfg.master_dir / "GBPUSD" / "status.json",
        {
            "last_complete_bar": iso(expected),
            "checked_at": iso(now),
            "policy_sha256": gbp_sha,
            "behind": False,
        },
    )
    obs = resources.observation()
    gbp_quotes = [q for q in obs["quotes"] if q.get("kind") == "master" and q.get("symbol") == "GBPUSD"]
    assert len(gbp_quotes) == 1
    assert gbp_quotes[0]["bar"] == iso(expected)
    assert gbp_quotes[0]["policy"] == gbp_sha
    assert gbp_quotes[0]["gaps"] == 0
