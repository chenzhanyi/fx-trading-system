"""kill -9 演練（體檢 §8.2 欠項 A）：工作站寫帳寫到一半被 SIGKILL，重啟後與沒被殺過的對照組逐筆相同。

每個殺點：臨時目錄建 E3 世界（Mac 帳本 seed 到假工作站、總台簽包 v1 推進收件匣）→ 子進程跑工作站各輪，
殺點第一次到達就 SIGKILL 自己 → 驗：帳本 integrity_check 通過、內容是對照組的前綴（沒有半筆、沒有重複）、
寄件匣鏈 verify 通過；Mac 這時拉一次、併帳（不許告警）→ 從死掉那一輪重啟子進程跑完 → Mac 再拉、併帳
→ 工作站帳本、targets.jsonl、Mac 帳本、Mac 端目標單、包狀態與對照組逐筆相同。

子進程與殺點在 tests/kill9_drill.py。全部在臨時目錄；不碰 data/、.edge/ 真目錄，不連工作站。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

import kill9_drill as kd
from fx.edge.outbox import Outbox
from fx.shadow import edge_apply as ea
from test_e3_end_to_end import WS, World

ROOT = Path(__file__).resolve().parents[1]
PIPES = ("pa", "pb")


def _child(tmp: Path, start: int, point: str | None, *extra: str) -> int:
    env = dict(__import__("os").environ)
    env["PYTHONPATH"] = f"{ROOT / 'src'}:{ROOT / 'tests'}"
    proc = subprocess.run([sys.executable, str(Path(kd.__file__)), str(tmp), str(start), point or "none", *extra],
                          cwd=str(tmp), env=env, capture_output=True, text=True, timeout=300)
    if proc.returncode not in (0, -9):
        raise AssertionError(f"子進程異常 rc={proc.returncode}\n{proc.stdout}\n{proc.stderr}")
    return proc.returncode


def _world(tmp: Path) -> World:
    tmp.mkdir(parents=True)
    w = World(tmp)
    out = w.release(list(PIPES))
    assert out["version"] == 1 and out["pushed"]
    w.close()                                   # 工作站那一側交給子進程（寄件匣單寫者）
    return w


def _ledger_rows(path: Path) -> dict:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        out = {"bars": db.execute("SELECT time, row FROM bars ORDER BY time").fetchall(),
               "skips": db.execute("SELECT start, end, row FROM skips ORDER BY start").fetchall(),
               "status": db.execute("SELECT status FROM pipeline").fetchone()[0]}
        for kind in ("trades", "orders", "rejects"):
            rows = db.execute("SELECT seq, row FROM ledger WHERE kind = ? ORDER BY seq", (kind,)).fetchall()
            assert [s for s, _ in rows] == list(range(len(rows))), f"{kind} 的 seq 不連續"
            out[kind] = [r for _, r in rows]
        return out


def _final(w: World) -> dict:
    edge = kd.edge_dir(w.tmp)
    out = {}
    for p in PIPES:
        ws = _ledger_rows(edge / "shadow" / p / "ledger.sqlite3")
        mac = _ledger_rows(w.root / p / "ledger.sqlite3")
        out[p] = {"ws": ws, "mac": mac, "ws_targets": w.ws_targets(p), "mac_targets": w.mac_targets(p)}
    ws_state = w.ws_state()
    out["pm"] = {k: ws_state[k] for k in ("active_version", "entry_state", "targets_sent", "queue", "retiring")}
    out["events"] = [{k: v for k, v in e.items() if k not in ("seq",)} for e in w.events()]
    return out


def _is_prefix(part: dict, full: dict, where: str):
    for key in ("bars", "skips", "trades", "orders", "rejects"):
        n = len(part[key])
        assert part[key] == full[key][:n], f"{where}：{key} 不是對照組的前綴（半筆或錯行）"


@pytest.fixture(scope="module")
def control(tmp_path_factory):
    w = _world(tmp_path_factory.mktemp("kill9") / "control")
    assert _child(w.tmp, 0, None) == 0
    assert json.loads((w.tmp / "child_errors.json").read_text()) == []
    w.mac()
    final = _final(w)
    for p in PIPES:                              # 對照組本身：工作站與 Mac 逐行相同，且確實有成交與目標單
        assert final[p]["ws"] == final[p]["mac"] and final[p]["ws_targets"] == final[p]["mac_targets"]
    assert final["pa"]["ws"]["trades"] and final["pb"]["ws"]["trades"]
    assert len(final["pa"]["ws_targets"].splitlines()) >= 2
    return final


@pytest.mark.parametrize("point", sorted(kd.POINTS))
def test_kill9_then_restart_matches_control(tmp_path, control, point):
    w = _world(tmp_path / "drill")
    assert _child(w.tmp, 0, point) == -9, f"殺點 {point} 沒有到達"
    fired = json.loads((w.tmp / "fired.json").read_text())
    assert fired["point"] == point
    progress = w.tmp / "progress.json"
    done = json.loads(progress.read_text())["done"] if progress.exists() else -1
    assert done == fired["round"] - 1

    # 剛被殺：帳本可讀、沒有半筆與重複（是對照組最終帳本的前綴）、寄件匣鏈不斷
    edge = kd.edge_dir(w.tmp)
    for p in PIPES:
        _is_prefix(_ledger_rows(edge / "shadow" / p / "ledger.sqlite3"), control[p]["ws"], f"{point}/{p} 殺後")
    verify = Outbox(edge / "outbox").verify()
    assert verify["ok"], verify
    # Mac 此刻拉一次（可能讀到半組、半行），不許告警
    w.mac()
    for p in PIPES:
        _is_prefix(_ledger_rows(w.root / p / "ledger.sqlite3"), control[p]["mac"], f"{point}/{p} Mac 殺後")

    # 重啟：從死掉那一輪接著跑完
    assert _child(w.tmp, fired["round"], None) == 0
    assert json.loads((w.tmp / "child_errors.json").read_text()) == []
    w.mac()
    assert not ea.read_alarms(w.data_dir / WS)
    final = _final(w)
    for p in PIPES:
        assert final[p]["ws"] == control[p]["ws"], f"{point}/{p} 工作站帳本與對照組不同"
        assert final[p]["mac"] == control[p]["mac"], f"{point}/{p} Mac 帳本與對照組不同"
        assert final[p]["ws_targets"] == control[p]["ws_targets"], f"{point}/{p} 工作站目標單與對照組不同"
        assert final[p]["mac_targets"] == control[p]["mac_targets"], f"{point}/{p} Mac 目標單與對照組不同"
    assert final["pm"] == control["pm"]
    assert final["events"] == control["events"]
    verify = Outbox(edge / "outbox").verify()
    assert verify["ok"], verify


@pytest.mark.parametrize("point", ["pub_after_inflight", "pub_between_parts", "pub_before_published"])
def test_publisher_killed_while_shadow_keeps_writing(tmp_path, control, point):
    """發佈器死後、重啟前影子又寫了新行：重發的那組必須與死前逐行相同（只發到 inflight 記的行數），
    Mac 不告警、不拒收；最終帳本與對照組相同。目標單的 recorded_at／判定根因輪次錯開而不比對照組，
    只比工作站與 Mac 兩邊逐字相同。"""
    w = _world(tmp_path / "drill")
    assert _child(w.tmp, 0, point) == -9
    fired = json.loads((w.tmp / "fired.json").read_text())
    assert fired["round"] + 1 < len(kd.ROUNDS)
    edge = kd.edge_dir(w.tmp)
    inflight = {p: (edge / "shadow" / p / "publish_inflight.json").exists() for p in PIPES}
    assert any(inflight.values()), "殺點沒有留下 publish_inflight.json，照不到截斷重發"
    w.mac()
    assert _child(w.tmp, fired["round"], None, "--lane-ahead") == 0
    assert json.loads((w.tmp / "child_errors.json").read_text()) == []
    w.mac()
    assert not ea.read_alarms(w.data_dir / WS)
    final = _final(w)
    for p in PIPES:
        assert final[p]["ws"] == control[p]["ws"] and final[p]["mac"] == control[p]["mac"], p
        assert final[p]["ws_targets"] == final[p]["mac_targets"], p
    assert Outbox(edge / "outbox").verify()["ok"]
