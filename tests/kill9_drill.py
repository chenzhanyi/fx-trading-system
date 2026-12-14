"""kill -9 演練（體檢 §8.2 欠項）：工作站一輪「影子推進 → E2 發佈 → E3 包管理器」寫到一半被 SIGKILL。

用法（由 tests/test_kill9_drill.py 驅動；也可手動）：
    python tests/kill9_drill.py <world 目錄> <起始輪序號> <殺點|none>

世界由 test_e3_end_to_end.World 在臨時目錄建好（Mac 帳本真 seed 到假工作站、總台簽包推進收件匣），
本檔的子進程只重建工作站那一側（ShadowLane、Outbox、Publisher、PackageManager），從第 <起始輪> 輪跑到最後一輪，
每輪做完把序號寫進 progress.json。殺點在本輪第一次到達時 SIGKILL 自己（之前先記下 fired.json）；
父進程看到 -9 後，按 progress.json 從死掉的那一輪重啟一個不帶殺點的子進程跑完。

全部在臨時目錄；不碰 data/、.edge/ 真目錄，不連工作站。環境變數（FX_MASTER_DIR 等）由父進程（pytest 的
conftest）繼承下來。
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROUNDS = ["10:05:30", "10:07:00", "10:09:00", "10:11:00", "10:13:00", "10:15:00", "10:17:00", "10:19:00",
          "10:21:00", "10:23:00", "10:25:00", "10:27:00"]
MAX_BARS = 1                                   # 每片一根 K 線 ⟹ 一組增量多片，才照得到「片與片之間」

# 殺點 → 說明（報告用）
POINTS = {
    "bars_mid": "影子 commit：bars 寫了一半（交易未提交）",
    "ledger_mid": "影子 commit：ledger 寫了一半（交易未提交）",
    "before_commit": "影子 commit：status 已更新、交易提交前",
    "after_commit": "影子 commit 已提交、發佈與目標單之前",
    "pub_after_inflight": "E2：publish_inflight.json 已寫、寄件匣未寫",
    "pub_between_parts": "E2：一組多片只寫進寄件匣第一片",
    "pub_before_published": "E2：整組已進寄件匣、published.json 未更新",
    "pub_after_published": "E2：published.json 已更新、inflight 未刪",
    "outbox_torn_line": "寄件匣：一行只寫了一半",
    "pm_target_torn_line": "E3：targets.jsonl 一行只寫了一半",
    "pm_after_target_line": "E3：targets.jsonl 已寫、寄件匣未寫",
    "pm_after_target_outbox": "E3：目標單已進寄件匣、state.targets_sent 未更新",
    "pm_state_with_queue": "E3：state.json 已寫（事件排隊中）、事件未送",
    "pm_after_event_outbox": "E3：事件已進寄件匣、state.queue 未清",
}


def edge_dir(tmp: Path) -> Path:
    return tmp / "ws-root" / ".edge"


def _die(tmp: Path, point: str, rnd: int):
    path = tmp / "fired.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"point": point, "round": rnd}, f)
        f.flush()
        os.fsync(f.fileno())
    os.kill(os.getpid(), signal.SIGKILL)


class _Db:
    """Journal.connect 交出的連線代理：在指定的 SQL 寫到一半時自殺（仍在同一個未提交的交易裡）。"""

    def __init__(self, db, table, die):
        self._db, self._table, self._die = db, table, die
        self.status_written = False

    def execute(self, sql, *args):
        out = self._db.execute(sql, *args)
        if sql.startswith("UPDATE pipeline SET status"):
            self.status_written = True
        return out

    def executemany(self, sql, rows):
        rows = list(rows)
        if self._table and sql.startswith(self._table) and rows:
            self._db.executemany(sql, rows[: len(rows) // 2])
            self._die()
        return self._db.executemany(sql, rows)

    def __getattr__(self, name):
        return getattr(self._db, name)


def arm(point: str | None, tmp: Path, current_round):
    """按殺點打猴子補丁。current_round() 回傳目前輪序號（記進 fired.json）。"""
    if not point:
        return
    from fx.edge import outbox as ob
    from fx.edge import package_manager as pmod
    from fx.edge import publisher as pubm
    from fx.edge import shadow_protocol as sp
    from fx.shadow import journal as jm

    die = lambda: _die(tmp, point, current_round())   # noqa: E731

    if point in ("bars_mid", "ledger_mid", "before_commit"):
        table = {"bars_mid": "INSERT INTO bars", "ledger_mid": "INSERT INTO ledger"}.get(point)

        @contextmanager
        def connect(self, *, write=False):
            uri = self.path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
            with closing(sqlite3.connect(uri, uri=True)) as db, db:
                proxy = _Db(db, table, die)
                yield proxy
                if point == "before_commit" and proxy.status_written:
                    die()                     # with 區塊結束（COMMIT）之前

        jm.Journal.connect = connect
        return

    if point == "after_commit":
        orig = jm.Journal.commit

        def commit(self, *a, **kw):
            orig(self, *a, **kw)
            die()
        jm.Journal.commit = commit
        return

    if point in ("pub_after_inflight",) or point in ("pub_before_published", "pub_after_published"):
        orig = pubm.atomic_write_json

        def write(path, obj, **kw):
            path = Path(path)
            if point == "pub_before_published" and path.name == pubm.PUBLISHED and (path.parent / pubm.INFLIGHT).exists():
                die()
            orig(path, obj, **kw)
            if point == "pub_after_inflight" and path.name == pubm.INFLIGHT:
                die()
            if point == "pub_after_published" and path.name == pubm.PUBLISHED and (path.parent / pubm.INFLIGHT).exists():
                die()
        pubm.atomic_write_json = write
        return

    orig_append = ob.Outbox.append
    if point == "pub_between_parts":
        def append(self, kind, path, body, at):
            if kind == sp.KIND_COMMIT and json.loads(body)["part"] >= 1:
                die()                         # 同組的第 0 片已寫進寄件匣
            return orig_append(self, kind, path, body, at)
        ob.Outbox.append = append
        return

    if point == "outbox_torn_line":
        def append(self, kind, path, body, at):
            if kind == sp.KIND_COMMIT:
                rec = {"seq": self.last_seq + 1, "at": ob.iso(at), "kind": kind, "path": path,
                       "body": __import__("base64").b64encode(body).decode("ascii"), "prev": self.last_h}
                rec["h"] = ob.record_hash(rec["prev"], rec)
                line = ob.encode_line(rec)
                f = self._handle(ob.segment_name(at) if not self.segments
                                 else max(ob.segment_name(at), self.segments[-1]["name"]))
                f.seek(0, os.SEEK_END)
                f.write(line[: len(line) // 2])
                f.flush()
                os.fsync(f.fileno())
                die()
            return orig_append(self, kind, path, body, at)
        ob.Outbox.append = append
        return

    if point in ("pm_target_torn_line", "pm_after_target_line"):
        orig = pmod.append_line

        def append_line(path, line):
            if point == "pm_target_torn_line":
                payload = (line + "\n").encode("utf-8")
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
                os.write(fd, payload[: len(payload) // 2])
                os.fsync(fd)
                os.close(fd)
                die()
            orig(path, line)
            die()
        pmod.append_line = append_line
        return

    if point in ("pm_after_target_outbox", "pm_after_event_outbox"):
        kind_wanted = pmod.TARGET_KIND if point == "pm_after_target_outbox" else pmod.EVENT_KIND

        def append(self, kind, path, body, at):
            rec = orig_append(self, kind, path, body, at)
            if kind == kind_wanted:
                die()
            return rec
        ob.Outbox.append = append
        return

    if point == "pm_state_with_queue":
        orig = pmod.PackageManager._save

        def save(self, st):
            orig(self, st)
            if st["queue"]:
                die()
        pmod.PackageManager._save = save
        return

    raise SystemExit(f"未知殺點 {point}")


def run(tmp: Path, start: int, point: str | None, *, lane_ahead=False):
    sys.path.insert(0, str(HERE))
    import pandas as pd
    from fx.edge.outbox import Outbox
    from fx.edge.package_manager import PackageManager
    from fx.edge.publisher import Publisher
    from fx.edge.shadow_lane import ShadowLane
    from fx.shadow.compose import build_feed
    from test_e3_end_to_end import WS, T

    edge = edge_dir(tmp)
    clock = {"t": T(ROUNDS[start]), "i": start}
    arm(point, tmp, lambda: clock["i"])
    feed = build_feed({}, tmp / "ws-live", tmp / "ws-state.json", routes={}, policy_path=tmp / "no-policy.yaml")
    lane = ShadowLane(edge / "shadow", feed, status_file=edge / "state" / "shadow_status.json",
                      clock=lambda: pd.Timestamp(clock["t"], unit="s", tz="UTC"), log=lambda m: None)
    outbox = Outbox(edge / "outbox", writer=True, now=lambda: clock["t"])
    publisher = Publisher(edge / "shadow", outbox, now=lambda: clock["t"], max_bars=MAX_BARS)
    pm = PackageManager(edge, outbox, workstation=WS, now=lambda: clock["t"], routing_file=tmp / "live_routing.yaml")
    errors = []
    if lane_ahead:
        # 工作站上影子進程與發佈器是兩個進程：發佈器死掉重啟之前，影子可能已經又寫了新行。
        # 先讓影子推進到下一輪，再從死掉那一輪接著發佈（publish_inflight.json 的截斷就是為這個）。
        clock["t"] = T(ROUNDS[start + 1])
        lane.step()
    for i in range(start, len(ROUNDS)):
        clock["i"], clock["t"] = i, T(ROUNDS[i])
        lane.step()
        pub = publisher.run_once()
        out = pm.run_once()
        errors += [f"{ROUNDS[i]} 發佈 {k}: {v['error']}" for k, v in pub["pipelines"].items() if v["error"]]
        lane_err = {k: v for k, v in lane.status().get("pipelines", {}).items() if v.get("error")}
        errors += [f"{ROUNDS[i]} 影子 {k}: {v['error']}" for k, v in lane_err.items()]
        errs = out["errors"]
        errors += [f"{ROUNDS[i]} 包管理器 {k}: {v}" for k, v in
                   {"fatal": errs["fatal"], "inbox": errs["inbox"], **errs["steps"], **errs["pipelines"]}.items() if v]
        (tmp / "progress.json").write_text(json.dumps({"done": i}), encoding="utf-8")
    lane.close()
    outbox.close()
    (tmp / "child_errors.json").write_text(json.dumps(errors, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    tmp_arg, start_arg, point_arg = sys.argv[1:4]
    run(Path(tmp_arg), int(start_arg), None if point_arg == "none" else point_arg,
        lane_ahead="--lane-ahead" in sys.argv[4:])
