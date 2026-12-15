"""E3 總台匯總：讀工作站寄件匣鏡像裡的策略包記錄，記事件、維護工作站回報的狀態、核對目標單（設計 §12.5）。

由 ``fx shadow run`` 每輪呼叫（在 E2 併帳器之後），與併帳器各用各的游標：
- 鏡像 ``data/edge/<工作站>/outbox/``（edge pull 寫）；游標 ``data/edge/<工作站>/packages/cursor.json``。
- ``kind="package_event"``（path=版本號）⟹ 原文加 seq 追加到 ``packages/events.jsonl``，並更新
  ``packages/state.json``：工作站回報的生效版本、待生效版本、見過的最大版本、拒收紀錄、各條狀態（生效中／待生效／
  退役中／已退役）與該條的閘門狀態（給核對用）、注意事項（拒收、核對不符）。
- ``kind="target_book"``（path=管道）⟹ 原文追加到 ``data/edge/<工作站>/live_targets/<管道>/targets.jsonl``，
  並排進待核對。

核對：Mac 用本機這條管道的影子帳本（edge 階段由併帳器寫的 ``data/shadow/<管道>``）在**同一時刻**的狀態，加上
該條當時的閘門狀態，以 ``package_gate.derive_gated`` 重算目標，比對 intent_sha256。
- 「當時的閘門狀態」＝事件（entry_effective／active 的 detail.entry_state）裡、工作站時鐘 at ≤ 目標單 recorded_at
  的最後一份。工作站同一輪是先送目標單、後送事件，所以讀到目標單後要等鏡像再讀過幾秒的記錄（或在 Mac 上等
  ``SETTLE_WAIT_S``）才核對。
- 「同一時刻」＝目標單 ``shadow.as_of``。帳本只存最新狀態，所以併帳器每併入一組就經 ``observe`` 把那一刻的
  config 與執行快照交給這裡記住（記憶體，每管道最近 ``HISTORY_PER_PIPELINE`` 個時刻）。
- 帳本還沒併到那一刻（帳本 as_of 早於目標）⟹ 延後到下一輪，不報不符；
- 帳本已越過那一刻、又沒有記住當時的狀態（例如 Mac 重啟後）⟹ 記「略過」，不報不符；
- 工作站沒有回報這條的閘門狀態 ⟹ 記「無法核對」，不報不符；
- 待核對超過 ``PENDING_MAX_S`` 仍等不到 ⟹ 記「略過」。

寫入順序：追加檔（以 seq／目標 seq 去重）→ 狀態與核對檔 → 游標；中途崩潰重讀時不會重複追加、狀態轉移冪等。
"""
from __future__ import annotations

import copy
import json
import os
import sys
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path

KIND_EVENT = "package_event"
KIND_TARGET = "target_book"
KINDS = (KIND_EVENT, KIND_TARGET)
EVENTS = ("received", "rejected", "staged", "entry_effective", "active", "rolled_back", "retired_done",
          "control_rejected", "real_armed", "real_disarmed", "drill_book", "drill_rejected")
HISTORY_PER_PIPELINE = 2000
PENDING_MAX = 2000
PENDING_MAX_S = 6 * 3600
MISMATCH_KEEP = 50
MISMATCH_ALERT_S = 24 * 3600
MAX_RECORDS_PER_ROUND = 20000
EVENT_DIGESTS = 500
GATE_KEEP = 20
SETTLE_S = 5.0                 # 鏡像讀到目標單之後這麼多秒（工作站時鐘）的記錄 ⟹ 同一輪的閘門事件一定已讀到
SETTLE_WAIT_S = 120.0          # 或者在 Mac 上已等了這麼久（休市時後面可能很久沒有新記錄）
ROUND_BUDGET_S = 10.0
GENESIS = "0" * 64


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def _parse(value) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


def _norm(value) -> str | None:
    """時刻統一成 target_book 的寫法（UTC ISO），找快照時當鍵用。"""
    if value is None:
        return None
    from ..live.target_book import iso_utc
    try:
        return iso_utc(value)
    except (ValueError, TypeError):
        return None


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _tail_line(path: Path) -> bytes | None:
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            if size == 0:
                return None
            stream.seek(max(0, size - (1 << 20)))
            data = stream.read()
    except FileNotFoundError:
        return None
    lines = [x for x in data.split(b"\n") if x.strip()]
    return lines[-1] if lines else None


def _append(path: Path, line: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as stream:
        stream.write(line.encode("utf-8") + b"\n")
        stream.flush()
        os.fsync(stream.fileno())


class HostMirror:
    def __init__(self, owner: "PackageMirror", host: str):
        self.owner, self.host = owner, host
        self.base = Path(owner.data_dir) / host
        self.dir = self.base / "packages"
        from .edge_apply import MirrorReader
        self.reader = MirrorReader(self.base / "outbox")
        cursor = _read_json(self.dir / "cursor.json")
        seq, h = cursor.get("seq", 0), cursor.get("h", GENESIS)
        if type(seq) is not int or seq < 0 or not isinstance(h, str) or len(h) != 64:
            raise ValueError(f"{self.dir / 'cursor.json'} 讀不懂；請人工核對")
        self.pos = (seq, h)
        self.state = self._load_state()
        self.checks = self._load_checks()
        self.dirty = False
        self.last_at = cursor.get("at")              # 讀到的最後一筆記錄的時刻（工作站時鐘）

    def _load_state(self) -> dict:
        st = _read_json(self.dir / "state.json")
        base = {"v": 1, "workstation": self.host, "active_version": 0, "staged_version": None,
                "max_seen_version": 0, "accepted_max": 0, "entries": {}, "rejected": {}, "last_event": None,
                "control_rejected": None, "rolled_back": None, "event_digests": [], "alerts": [],
                "updated_at": None, "real_arm": {}}
        base.update({k: v for k, v in st.items() if k in base})
        return base

    def _load_checks(self) -> dict:
        ck = _read_json(self.dir / "checks.json")
        return {"pending": list(ck.get("pending") or []), "pipelines": dict(ck.get("pipelines") or {}),
                "mismatches": list(ck.get("mismatches") or [])}

    # 讀鏡像
    def run_once(self, *, max_records=MAX_RECORDS_PER_ROUND, budget_s=ROUND_BUDGET_S):
        from ..edge.outbox import ChainBroken
        deadline = time.monotonic() + budget_s
        try:
            while time.monotonic() < deadline and max_records > 0:
                batch = self.reader.read(self.pos[0], min(1000, max_records))
                if not batch:
                    break
                for rec, where in batch:
                    fresh = self.pos[0] == 0
                    if not fresh and (rec["seq"] != self.pos[0] + 1 or rec["prev"] != self.pos[1]):
                        raise ChainBroken(f"{self.host} 鏡像接不上：游標 seq {self.pos[0]}，讀到 seq {rec['seq']}")
                    if rec["kind"] in KINDS:
                        self._handle(rec)
                        self.dirty = True
                    self.pos = (rec["seq"], rec["h"])
                    self.last_at = rec["at"]
                    self.reader.hint = (where[0], where[1], rec["seq"] + 1)
                    max_records -= 1
            self.verify_pending()
        finally:
            self._save()

    def _save(self):
        from ..edge.outbox import atomic_write_json
        old = _read_json(self.dir / "cursor.json")
        alerts = self._alerts()
        if alerts != self.state.get("alerts"):
            self.state["alerts"] = alerts
            self.dirty = True
        if self.dirty:
            self.state["updated_at"] = _iso(_now())
            atomic_write_json(self.dir / "state.json", self.state)
            atomic_write_json(self.dir / "checks.json", self.checks)
            self.dirty = False
        if (old.get("seq"), old.get("h")) != self.pos:
            atomic_write_json(self.dir / "cursor.json", {"seq": self.pos[0], "h": self.pos[1], "at": self.last_at,
                                                         "updated_at": _iso(_now())})

    def _handle(self, rec):
        from ..edge.outbox import decode_body
        try:
            body = decode_body(rec).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            self._note_bad(rec, "內容不是 UTF-8 文字")
            return
        if rec["kind"] == KIND_EVENT:
            self._event(rec, body)
        else:
            self._target(rec, body)

    def _note_bad(self, rec, reason):
        self.owner.note(f"{self.host} seq {rec['seq']}（{rec['kind']}）讀不懂：{reason}")

    # 事件
    def _event(self, rec, body):
        import hashlib
        try:
            ev = json.loads(body)
            if not isinstance(ev, dict):
                raise ValueError("不是物件")
        except ValueError as exc:
            self._note_bad(rec, str(exc))
            return
        # 工作站崩潰重發的是同一份位元組（seq 不同）⟹ 以內容判重
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        seen = self.state["event_digests"]
        if digest in seen:
            return
        path = self.dir / "events.jsonl"
        tail = _tail_line(path)
        try:
            last_seq = json.loads(tail).get("seq") if tail else None
        except ValueError:
            last_seq = None
        if not isinstance(last_seq, int) or rec["seq"] > last_seq:
            _append(path, json.dumps({"seq": rec["seq"], "received_at": rec["at"], **ev}, ensure_ascii=False,
                                     sort_keys=True))
        seen.append(digest)
        del seen[:-EVENT_DIGESTS]
        self._apply_event(ev)

    def _manifest(self, version):
        if not isinstance(version, int) or version < 1:
            return None
        path = Path(self.owner.packages_dir) / self.host / f"pkg-{version}.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _item(self, version, pipeline):
        m = self._manifest(version)
        if m is None:
            return None
        return next((x for x in m["entries"] + m["retiring"] if x["pipeline"] == pipeline), None)

    def _set(self, pipeline, status, version, at, *, item=None):
        cur = dict(self.state["entries"].get(pipeline) or {})
        cur.update({"status": status, "version": version, "at": at})
        if item is not None:
            cur.update({"strategy_id": item.get("strategy_id"), "magic": item.get("magic")})
        cur.setdefault("gates", [])
        self.state["entries"][pipeline] = cur

    def _gate(self, pipeline, at, state, version):
        """記下這條管道的閘門狀態變更（工作站時鐘的 at）；核對時按目標單 recorded_at 取當時那一份。"""
        try:
            from ..edge.package import PackageError, validate_entry_state
            state = validate_entry_state({k: (state or {}).get(k) for k in ("role", "active_since", "retire_at")})
        except (PackageError, AttributeError):
            return
        if _parse(at) is None:
            return
        cur = self.state["entries"].setdefault(pipeline, {"status": None, "version": version, "at": at,
                                                          "gates": []})
        gates = cur.setdefault("gates", [])
        if gates and gates[-1]["state"] == state:
            return
        gates.append({"at": at, "state": state, "version": version})
        del gates[:-GATE_KEEP]

    def _stage_entries(self, detail, version, at):
        entries = detail.get("entries")
        if isinstance(entries, dict):
            for pipe, info in entries.items():
                change = (info or {}).get("change") if isinstance(info, dict) else None
                if isinstance(pipe, str) and change in ("added", "revived"):
                    self._set(pipe, "pending", version, at, item=self._item(version, pipe))
            return
        m = self._manifest(version)                         # 沒有細目 ⟹ 照本機的包推
        for e in (m or {}).get("entries") or []:
            if (self.state["entries"].get(e["pipeline"]) or {}).get("status") != "active":
                self._set(e["pipeline"], "pending", version, at, item=e)

    def _apply_event(self, ev):
        st = self.state
        kind, version, at = ev.get("event"), ev.get("version"), ev.get("at")
        detail = ev.get("detail") if isinstance(ev.get("detail"), dict) else {}
        pipe = ev.get("pipeline") if isinstance(ev.get("pipeline"), str) else None
        st["last_event"] = {k: ev.get(k) for k in ("event", "version", "pipeline", "at")}
        if kind in ("real_armed", "real_disarmed"):           # E4 真倉開啟／撤銷：與版本無關
            login = detail.get("login")
            if type(login) is int:
                st.setdefault("real_arm", {})[str(login)] = {"armed": kind == "real_armed", "at": at,
                                                             "issued_at": detail.get("issued_at")}
            return
        if isinstance(version, int) and kind != "control_rejected":
            st["max_seen_version"] = max(st.get("max_seen_version") or 0, version)
        if kind == "rejected":
            if isinstance(version, int):
                st["rejected"][str(version)] = {"at": at, "reasons": [str(r) for r in ev.get("reasons") or []][:20]}
                for k in sorted(st["rejected"], key=int)[:-50]:
                    st["rejected"].pop(k)
        elif kind == "control_rejected":
            st["control_rejected"] = {"at": at, "reasons": [str(r) for r in ev.get("reasons") or []][:20],
                                      "control": detail.get("control")}
        elif kind in ("staged", "rolled_back"):
            st["staged_version"] = version
            if isinstance(version, int) and kind == "staged":
                st["accepted_max"] = max(st.get("accepted_max") or 0, version)
            if kind == "rolled_back":
                st["control_rejected"] = None
                st["rolled_back"] = {"at": at, "from": detail.get("from"), "to": detail.get("to", version)}
            self._stage_entries(detail, version, at)
        elif kind == "entry_effective" and pipe:
            gate = detail.get("entry_state") if isinstance(detail.get("entry_state"), dict) else None
            role = (gate or {}).get("role") or ("retiring" if detail.get("change") == "removed" else "active")
            self._set(pipe, "retiring" if role == "retiring" else "active", version, at,
                      item=self._item(version, pipe))
            if gate is not None:
                self._gate(pipe, at, gate, version)
        elif kind == "active":
            if isinstance(version, int):
                st["active_version"] = version
                st["accepted_max"] = max(st.get("accepted_max") or 0, version)
            st["staged_version"] = None
            gates = detail.get("entry_state") if isinstance(detail.get("entry_state"), dict) else {}
            retiring = detail.get("retiring") if isinstance(detail.get("retiring"), dict) else {}
            for p, gate in sorted(gates.items()):
                if not isinstance(gate, dict):
                    continue
                done = bool((retiring.get(p) or {}).get("done")) if isinstance(retiring.get(p), dict) else False
                status = "retired" if done else ("retiring" if gate.get("role") == "retiring" else "active")
                self._set(p, status, version, at, item=self._item(version, p))
                self._gate(p, at, gate, version)
            for p in detail.get("retiring_dropped") or []:
                if isinstance(p, str):
                    self._set(p, "retired", version, at)
            if not gates:                                    # 沒有細目 ⟹ 照本機的包推
                m = self._manifest(version)
                if m is not None:
                    listed = {e["pipeline"] for e in m["entries"]} | {r["pipeline"] for r in m["retiring"]}
                    for e in m["entries"]:
                        self._set(e["pipeline"], "active", version, at, item=e)
                    for r in m["retiring"]:
                        if (st["entries"].get(r["pipeline"]) or {}).get("status") != "retired":
                            self._set(r["pipeline"], "retiring", version, at, item=r)
                    for p, e in list(st["entries"].items()):
                        if p not in listed and e.get("status") != "retired":
                            self._set(p, "retired", version, at)
        elif kind == "retired_done" and pipe:
            self._set(pipe, "retired", version, at)

    # 目標單
    def _target(self, rec, body):
        from ..live.target_book import decode_book
        from .runner import ID_RE
        pipe = rec["path"]
        if not ID_RE.fullmatch(pipe or ""):
            self._note_bad(rec, "管道代號不合法")
            return
        path = self.base / "live_targets" / pipe / "targets.jsonl"
        try:
            book = decode_book(body)
            if book.get("pipeline") != pipe:
                raise ValueError(f"目標單的 pipeline {book.get('pipeline')!r} 與記錄不同")
        except (ValueError, TypeError, KeyError) as exc:
            self._result(pipe, None, "mismatch", f"工作站的目標單格式不對：{str(exc)[:300]}", book=None)
            return
        tail = _tail_line(path)
        try:
            last_seq = json.loads(tail).get("seq") if tail else None
        except ValueError:
            last_seq = None
        if isinstance(last_seq, int) and book["seq"] <= last_seq:
            return                                             # 重讀到已追加過的（崩潰後或工作站補送）：不重複
        _append(path, body.rstrip("\n"))
        pend = self.checks["pending"]
        if any(p["pipeline"] == pipe and p["seq"] == book["seq"] for p in pend):
            return
        pend.append({"pipeline": pipe, "seq": book["seq"], "book": book, "record_at": rec["at"],
                     "queued_at": _iso(_now())})
        if len(pend) > PENDING_MAX:
            for p in pend[:len(pend) - PENDING_MAX]:
                self._result(p["pipeline"], p, "skipped", "待核對太多，最舊的不核對")
            del pend[:len(pend) - PENDING_MAX]

    # 核對
    def verify_pending(self):
        keep = []
        for item in self.checks["pending"]:
            outcome = self._verify(item)
            if outcome is None:
                queued = _parse(item.get("queued_at"))
                if queued is not None and _now() - queued > timedelta(seconds=PENDING_MAX_S):
                    self._result(item["pipeline"], item, "skipped", "等不到 Mac 帳本併到那一刻")
                else:
                    keep.append(item)
                continue
            self._result(item["pipeline"], item, *outcome)
        if keep != self.checks["pending"]:
            self.dirty = True
        self.checks["pending"] = keep

    def _settled(self, item) -> bool:
        """同一輪裡工作站先送目標單、後送閘門變更事件：等鏡像讀過它之後幾秒的記錄（或等一會兒）再核對。"""
        rec_at, last_at = _parse(item.get("record_at")), _parse(self.last_at)
        if rec_at is not None and last_at is not None and last_at >= rec_at + timedelta(seconds=SETTLE_S):
            return True
        queued = _parse(item.get("queued_at"))
        return queued is not None and _now() - queued >= timedelta(seconds=SETTLE_WAIT_S)

    def gate_at(self, pipe, recorded_at):
        """目標單 recorded_at 當時這條的閘門狀態與包版本：取工作站時鐘 at ≤ recorded_at 的最後一次變更。"""
        t = _parse(recorded_at)
        best = None
        for g in (self.state["entries"].get(pipe) or {}).get("gates") or []:
            at = _parse(g.get("at"))
            if t is not None and at is not None and at <= t:
                best = g
        return best

    def _verify(self, item):
        """回 (結果, 說明) 或 None（延後）。"""
        from ..edge.package import PackageError
        from ..edge.package_gate import derive_gated
        from ..edge.package import is_drill
        book = item["book"]
        if is_drill(item["pipeline"]):
            return "unknown", "演練條目的目標單來自簽名控制單，不由影子帳本推導（不重算）"
        if book.get("engine") != "native":
            return "unknown", "不是我方引擎的目標單"
        if not self._settled(item):
            return None
        gate = self.gate_at(item["pipeline"], book.get("recorded_at"))
        if gate is None:
            return "unknown", "工作站沒有回報這條當時的生效狀態"
        item["version"] = gate.get("version")
        as_of = _norm((book.get("shadow") or {}).get("as_of"))
        if as_of is None:
            return "unknown", "目標單沒有帶影子時刻"
        pipe = item["pipeline"]
        hit = self.owner.history.get(pipe, {}).get(as_of)
        if hit is None:
            ledger = self.owner.ledger_status(pipe)
            if ledger is None:
                return None
            config, status = ledger
            now_as_of = _norm(status.get("as_of"))
            if now_as_of is None or _parse(now_as_of) < _parse(as_of):
                return None                                    # 帳本還沒併到那一刻：延後
            if now_as_of != as_of or not isinstance(status.get("execution"), dict):
                return "skipped", "Mac 帳本已越過那一刻，沒有留下當時的狀態"
            hit = (config, status["execution"])
        config, execution = hit
        try:
            out = derive_gated(execution, config, gate["state"], seq=book["seq"], as_of_bar=book["as_of_bar"],
                               valid_until=book["valid_until"], recorded_at=book["recorded_at"],
                               shadow_as_of=as_of)
        except PackageError as exc:
            return "mismatch", "；".join(exc.reasons)[:500]
        except Exception as exc:                               # noqa: BLE001
            return "error", f"{type(exc).__name__}: {exc}"[:500]
        mine = out["book"]
        if mine["intent_sha256"] == book["intent_sha256"]:
            return "match", None
        diff = [key for key in ("status", "positions", "pending") if mine.get(key) != book.get(key)]
        return "mismatch", f"與 Mac 重算不同（{'、'.join(diff) or '意圖'}）"

    def _result(self, pipe, item, outcome, reason, book=None):
        row = self.checks["pipelines"].setdefault(pipe, {})
        row[outcome] = int(row.get(outcome) or 0) + 1
        book = book if book is not None else (item or {}).get("book") or {}
        last = {"outcome": outcome, "reason": reason, "seq": book.get("seq"), "as_of_bar": book.get("as_of_bar"),
                "version": (item or {}).get("version"), "at": _iso(_now())}
        row["last"] = last
        if outcome == "mismatch":
            self.checks["mismatches"].append({"pipeline": pipe, **last})
            self.checks["mismatches"] = self.checks["mismatches"][-MISMATCH_KEEP:]
            self.owner.note(f"{self.host}/{pipe} 目標單核對不符：{reason}")
        self.dirty = True

    def _alerts(self) -> list[str]:
        out = []
        st = self.state
        rejected = {int(k): v for k, v in (st.get("rejected") or {}).items() if str(k).isdigit()}
        if rejected:
            v = max(rejected)
            if v > max(st.get("accepted_max") or 0, st.get("active_version") or 0):
                reasons = "；".join(str(r) for r in (rejected[v].get("reasons") or [])[:2]) or "原因未回報"
                out.append(f"工作站 {self.host} 拒收策略包 v{v}：{reasons[:300]}")
        cr = st.get("control_rejected")
        if isinstance(cr, dict):
            reasons = "；".join(str(r) for r in (cr.get("reasons") or [])[:2]) or "原因未回報"
            out.append(f"工作站 {self.host} 拒收退回指令：{reasons[:300]}")
        cutoff = _now() - timedelta(seconds=MISMATCH_ALERT_S)
        recent = {}
        for m in self.checks["mismatches"]:
            t = _parse(m.get("at"))
            if t is not None and t >= cutoff:
                recent[m["pipeline"]] = recent.get(m["pipeline"], 0) + 1
        for pipe, n in sorted(recent.items()):
            out.append(f"工作站 {self.host} 的 {pipe} 目標單核對不符（近一天 {n} 份）")
        return out


class PackageMirror:
    """``fx shadow run`` 每輪呼叫 run_once(登記)；併帳器每併入一組呼叫 observe(config, status)。"""

    def __init__(self, root, data_dir, packages_dir, *, history=HISTORY_PER_PIPELINE):
        self.root, self.data_dir, self.packages_dir = Path(root), Path(data_dir), Path(packages_dir)
        self.history: dict[str, OrderedDict] = {}
        self.keep = history
        self.hosts: dict[str, HostMirror] = {}
        self._errors: dict[str, str] = {}
        self._notes: set[str] = set()

    def observe(self, config, status):
        """記住某管道在某一刻（status.as_of）的 config 與執行快照。失敗不拋。"""
        try:
            name = config.get("id")
            as_of = _norm(status.get("as_of"))
            execution = status.get("execution")
            if not isinstance(name, str) or as_of is None or not isinstance(execution, dict):
                return
            h = self.history.setdefault(name, OrderedDict())
            last = next(reversed(h.values()), None)
            kept = last[0] if last is not None and last[0] == config else copy.deepcopy(config)   # 設定不變就共用一份
            h[as_of] = (kept, copy.deepcopy(execution))         # 快照裡可能有 Timestamp ⟹ 不走 JSON
            h.move_to_end(as_of)
            while len(h) > self.keep:
                h.popitem(last=False)
        except Exception:                                       # noqa: BLE001 — 次要輸出，不影響併帳
            return

    def ledger_status(self, name):
        """Mac 本機這條管道帳本的 (config, status)；沒有 ⟹ None。"""
        from .edge_apply import RegistryError, read_registry, target_dir
        from .journal import Journal
        try:
            entry = read_registry(self.root).get(name)
        except RegistryError:
            entry = None
        directory = target_dir(self.root, self.data_dir, name, entry) if entry else self.root / name
        if directory is None:
            return None
        journal = Journal(Path(directory))
        if not journal.path.is_file():
            return None
        try:
            return journal.info()
        except Exception:                                       # noqa: BLE001
            return None

    def note(self, text):
        if text not in self._notes:
            self._notes.add(text)
            print(f"策略包匯總：{text}", file=sys.stderr, flush=True)

    def host_names(self, registry: dict | None) -> list[str]:
        from ..edge.package import WORKSTATION_RE
        names = {e["host"] for e in (registry or {}).values()}
        if self.packages_dir.is_dir():
            names.update(p.name for p in self.packages_dir.iterdir() if p.is_dir())
        return sorted(n for n in names if WORKSTATION_RE.fullmatch(n) and (self.data_dir / n / "outbox").is_dir())

    def run_once(self, registry: dict | None = None):
        for host in self.host_names(registry):
            try:
                if host not in self.hosts:
                    self.hosts[host] = HostMirror(self, host)
                self.hosts[host].run_once()
                self._errors.pop(host, None)
            except Exception as exc:                            # noqa: BLE001 — 下一輪從游標重建
                self.hosts.pop(host, None)
                reason = f"{type(exc).__name__}: {exc}"
                if self._errors.get(host) != reason:
                    print(f"策略包匯總（{host}）失敗：{reason}", file=sys.stderr, flush=True)
                self._errors[host] = reason


def alert_texts(data_dir) -> list[str]:
    """控制台用：各工作站 packages/state.json 的注意事項。"""
    out = []
    for path in sorted(Path(data_dir).glob("*/packages/state.json")):
        st = _read_json(path)
        out.extend(str(a) for a in st.get("alerts") or [] if a)
    return out
