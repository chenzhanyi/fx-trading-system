"""Mac 回傳程序的斷網演練回執。命令列發布控制檔，拉取程序寫自己的回執。"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .outbox import atomic_write_json, iso, parse_iso

DIR = "outage-drills"
CONTROL = "control.json"
RUN_ID = re.compile(r"[0-9a-f]{32}\Z")


def read_object(path: Path, *, optional=False) -> dict:
    try:
        obj = json.loads(path.read_bytes())
    except RecursionError as exc:
        raise ValueError(f"{path.name} 層次過深") from exc
    except FileNotFoundError:
        if optional:
            return {}
        raise
    if not isinstance(obj, dict):
        raise ValueError(f"{path.name} 格式錯誤")
    return obj


def read_control(directory: Path) -> dict:
    try:
        control = read_object(directory / CONTROL)
    except FileNotFoundError:
        return {}
    if (not isinstance(control.get("id"), str) or not RUN_ID.fullmatch(control["id"])
            or not isinstance(control.get("phase"), str) or control["phase"] not in {"pause", "resume", "finished"}
            or control.get("host") != directory.parent.name or not isinstance(control.get("registry"), dict)
            or not isinstance(control.get("shadow_dir"), str)):
        raise ValueError("演練控制檔格式錯誤")
    try:
        parse_iso(control.get("requested_at"))
        if control["phase"] != "pause":
            parse_iso(control.get("released_at"))
        run = directory / control["id"]
        if control["phase"] == "pause" and (run / "result.json").exists():
            raise ValueError("此演練已完成，不能再次暫停")
        if control["phase"] != "finished":
            initial = read_object(run / "start.json")
            if initial != {**{k: v for k, v in control.items() if k != "released_at"}, "phase": "pause"}:
                raise ValueError("演練控制檔與開始意圖不符")
    except (FileNotFoundError, OverflowError, RecursionError) as exc:
        raise ValueError("演練開始意圖或時間無法核對") from exc
    return control


class PullDrill:
    def __init__(self, host_dir: Path, now):
        self.directory = host_dir / DIR
        self.now = now
        self.stamp = None
        self.control = {}
        self.target = None

    @property
    def run_dir(self):
        return self.directory / self.control["id"]

    def _fault(self, reason):
        """演練的檔案故障只使該次證據失效；一般回傳繼續。"""
        fault = {"at": iso(self.now()), "id": self.control.get("id"), "reason": reason}
        paths = [self.directory / "control_error.json"]
        if self.control:
            paths.insert(0, self.run_dir / "interrupted.json")
        for path in paths:
            try:
                atomic_write_json(path, fault)
            except OSError:
                pass
        self.control, self.target = {}, None

    def pausing(self) -> bool:
        """一般拉取每筆只查檔案屬性；演練命令以原子替換發布。"""
        try:
            st = (self.directory / CONTROL).stat()
            stamp = st.st_ino, st.st_mtime_ns
        except FileNotFoundError:
            stamp = None
        except OSError:
            stamp = "unreadable"
        if stamp != self.stamp:
            self.stamp = stamp
            try:
                control = read_control(self.directory)
                if not control and self.control.get("phase") in {"pause", "resume"}:
                    raise ValueError("進行中的控制檔已消失")
            except (ValueError, OSError):
                self._fault("控制檔消失、毀損或無法讀取，Mac 已恢復一般回傳")
            else:
                self.control = control
                self.target = None
        return self.control.get("phase") == "pause"

    def paused(self, cursor, mirror) -> bool:
        """呼叫時上一連線已關閉，游標不再前進。程序重啟沿用最初回執。"""
        path = self.run_dir / "paused.json"
        try:
            if not path.exists():
                atomic_write_json(path, {"at": iso(self.now()), "seq": cursor["seq"], "h": cursor["h"],
                                         "segment": mirror.last_name if mirror.last_seq == cursor["seq"] else None})
        except OSError:
            self._fault("暫停回執無法儲存，Mac 已恢復一般回傳")
            return False
        return True

    def connected(self, last_seq, cursor):
        """釘住恢復後第一次握手的工作站尾號；重連時不能縮小或延後驗收範圍。"""
        if self.control.get("phase") != "resume":
            return
        try:
            path = self.run_dir / "head.json"
            if path.exists():
                head = read_object(path)
            else:
                head = {"seq": last_seq, "at": iso(self.now()), "cursor_seq": cursor["seq"], "cursor_h": cursor["h"]}
                atomic_write_json(path, head)
            if type(head.get("seq")) is not int:
                raise ValueError("恢復尾號不合法")
            if not (self.run_dir / "caught.json").exists():
                if cursor["seq"] > head["seq"]:
                    raise ValueError("游標已越過復連尾號且缺少追平時刻")
                self.target = head["seq"]
                self.advanced(cursor)
        except (OSError, ValueError):
            self._fault("恢復握手回執無法讀寫，Mac 繼續一般回傳")

    def advanced(self, cursor):
        if self.target is not None and cursor["seq"] == self.target:
            try:
                atomic_write_json(self.run_dir / "caught.json",
                                  {"at": iso(self.now()), "seq": cursor["seq"], "h": cursor["h"]})
            except OSError:
                self._fault("追平回執無法儲存，Mac 繼續一般回傳")
            self.target = None
