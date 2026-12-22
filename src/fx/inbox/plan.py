"""轉換計劃：把用戶在收件庫選的一批想法，按設置分批送進策略生成隊列。

- 同一時間只有一個進行中的計劃；狀態寫在文件裡（默認 `.cache/inbox/轉換計劃.json`，不入庫）。
  服務重啟後依原啟動記錄續跑；上一步的執行結果不明時，留下原因等人工核實。
- 計劃自己控制送進隊列的節奏：同時在跑的不超過「並發」（且不超過流程的 max_parallel）；設了「只在這些鐘點之間跑」
  就只在那段時間裡啟動新任務；設了「每個額度窗口最多啟動 N 個」就數窗口內已啟動的個數（窗口 = 最近 window_hours 小時，
  且從最近一次額度恢復算起）。已經在跑的任務不受這兩條限制，跑完當前這條鏈。
- 想法是在輪到它時才導入（建 strategies/<代號>/），取消計劃不會留下沒開始的空目錄。
- 額度：流程遇到額度用盡會暫停整個隊列。計劃開了「自動恢復」時，從錯誤信息裡解析重置時間
  （例如「resets 4pm (America/Los_Angeles)」「|1762900000」「try again in 2 hours」），到點加兩分鐘自動恢復；
  解析不了就按間隔（默認 30 分鐘）重試。恢復後還沒有任何一步成功就又額度用盡，算一次「恢復即失敗」，
  下一次等待時間按 2 的次方加倍（最長 12 小時）；連續 max_failures 次就停止自動恢復，頁面提示用戶手動處理。
- 額度恢復或尚未開始的步驟重新排上時，沿用原啟動記錄與重試次數。
- 單筆生成失敗會留下原因並讓出名額。開啟自動重試時，先啟動其他可排入的新策略，再從失敗步驟重試一次。
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..genflow import state as gst
from ..genflow.flow import FlowError, check_models
from . import dependencies
from .lineage import family_id_for_key

TERMINAL = {"done", "failed", "skipped", "cancelled", "waiting"}
ITEM_LABEL = {"pending": "已排隊", "running": "轉換中", "done": "完成", "failed": "失敗", "skipped": "跳過",
              "cancelled": "已取消", "waiting": "停下等你處理"}
WAITING_STATES = {"awaiting_ruling", "engine_gap", "impl_blocked", "review_mismatch", "review_unclear", "zero_trades"}
FAILED_STATES = {"sheet_failed", "impl_failed", "review_failed", "error"}
RESTART_STATES = {"quota", "interrupted", "imported"}
MAX_BACKOFF_H = 12
MARGIN = timedelta(minutes=2)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds") if t else None


def _parse_iso(s) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# ── 重置時間 ─────────────────────────────────────────────
_MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_RESET_RE = re.compile(
    r"reset(?:s|ting)?\s*(?:at|on)?\s*"
    r"(?:(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s*(?:at\s*)?)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?"
    r"(?:\s*\(?\s*(?P<tz>UTC|GMT|[A-Za-z]+/[A-Za-z_]+(?:/[A-Za-z_]+)?)\s*\)?)?", re.I)
_EPOCH_RE = re.compile(r"\|\s*(\d{10})(?!\d)")
_IN_RE = re.compile(r"\b(?:in|after)\s+(?=\d)(?:(?P<h>\d+(?:\.\d+)?)\s*(?:h|hr|hrs|hours?)\b)?"
                    r"\s*(?:(?P<m>\d+)\s*(?:m|min|mins|minutes?)\b)?", re.I)
_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})")


def parse_reset(text: str, now: datetime | None = None) -> datetime | None:
    """從額度錯誤信息裡找重置時間（UTC）。找不到返回 None。"""
    now = now or _now()
    text = text or ""
    m = _EPOCH_RE.search(text)
    if m:
        t = datetime.fromtimestamp(int(m.group(1)), timezone.utc)
        if now - timedelta(days=1) < t < now + timedelta(days=8):
            return t
    m = _ISO_RE.search(text)
    if m:
        t = _parse_iso(m.group(0).replace("Z", "+00:00"))
        if t and now - timedelta(days=1) < t < now + timedelta(days=8):
            return t
    for m in _RESET_RE.finditer(text):
        h = int(m.group("h"))
        mi = int(m.group("m") or 0)
        ap = (m.group("ap") or "").lower()
        if not ap and not m.group("m"):
            continue                                  # 「resets 4」這種沒有 am/pm 也沒有分鐘的，不猜
        if ap:
            if not 1 <= h <= 12:
                continue
            h = (h % 12) + (12 if ap == "pm" else 0)
        if h > 23 or mi > 59:
            continue
        tzname = m.group("tz")
        try:
            tz = timezone.utc if not tzname or tzname.upper() in ("UTC", "GMT") else ZoneInfo(tzname)
        except (ZoneInfoNotFoundError, ValueError):
            tz = None
        if tz is None:
            continue
        if not tzname:
            tz = datetime.now().astimezone().tzinfo           # 沒寫時區：按本機時區
        local_now = now.astimezone(tz)
        if m.group("mon"):
            mon, day = _MONTHS[m.group("mon").lower()[:3]], int(m.group("day"))
            try:
                t = datetime(local_now.year, mon, day, h, mi, tzinfo=tz)
            except ValueError:
                continue
            if t < now - timedelta(days=1):
                t = t.replace(year=t.year + 1)
        else:
            t = local_now.replace(hour=h, minute=mi, second=0, microsecond=0)
            if t <= local_now:
                t += timedelta(days=1)
        return t.astimezone(timezone.utc)
    for m in _IN_RE.finditer(text):
        if m.group("h") or m.group("m"):
            return now + timedelta(hours=float(m.group("h") or 0), minutes=int(m.group("m") or 0))
    return None


# ── 時段 ────────────────────────────────────────────────
HOURS_RE = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\s*[-–~至]\s*([01]?\d|2[0-4]):([0-5]\d)\s*$")


def check_hours(spec) -> str | None:
    if spec in (None, ""):
        return None
    if not isinstance(spec, str) or not HOURS_RE.match(spec):
        raise ValueError("鐘點格式應是「22:00-06:00」這樣（本機時間，可以跨午夜）")
    a, b = _hours(spec)
    if a == b:
        raise ValueError("起止鐘點不能相同")
    if b > 24 * 60:
        raise ValueError("結束鐘點最晚為 24:00")
    return spec.strip()


def _hours(spec: str) -> tuple[int, int]:
    m = HOURS_RE.match(spec)
    return int(m.group(1)) * 60 + int(m.group(2)), int(m.group(3)) * 60 + int(m.group(4))


def in_hours(spec: str | None, now_local: datetime) -> bool:
    """本機時間是否落在 [起, 止)；止 < 起 表示跨午夜。"""
    if not spec:
        return True
    a, b = _hours(spec)
    x = now_local.hour * 60 + now_local.minute
    return a <= x < b if a < b else (x >= a or x < b)


class PlanError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class PlanManager:
    """source(key) → {"text", "symbol", "fingerprint", "path", "title"}（由收件庫提供；找不到拋 KeyError）。"""

    def __init__(self, flow, store, path: Path, source, *, defaults: dict | None = None, clock=_now,
                 local_tz=None, start_thread: bool = True, tick_s: float = 2.0):
        self.flow = flow
        self.store = store
        self.path = Path(path)
        self.source = source
        self.d = dict(defaults or {})
        self.clock = clock
        self.local_tz = local_tz
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self.data = self._load()
        self._set_quota_control(bool(self.data.get("active")))
        self._restore_pause()
        self._thread = None
        if start_thread:
            self._thread = threading.Thread(target=self._loop, args=(tick_s,), daemon=True, name="inbox-plan")
            self._thread.start()

    # ── 文件 ────────────────────────────────────────────
    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            d = {}
        except (OSError, ValueError) as exc:
            raise PlanError(503, "無法讀取收件計畫記錄，請核對檔案後再啟動") from exc
        if (not isinstance(d, dict) or not isinstance(d.get("history", []), list)
                or d.get("active") is not None and not isinstance(d["active"], dict)):
            raise PlanError(503, "收件計畫記錄格式無效，請核對檔案後再啟動")
        d.setdefault("active", None)
        d.setdefault("history", [])
        return d

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def _set_quota_control(self, active):
        if control := getattr(self.flow, "set_plan_quota_control", None):
            control(active)

    def _restore_pause(self):
        """接手舊版只寫在計畫裡的額度暫停；新版的隊列有獨立持久紀錄。"""
        p = self.data.get("active")
        q = (p or {}).get("quota") or {}
        if p and q.get("active") and not self.flow.paused and not getattr(self.flow, "_has_pause_record", False):
            ra = _parse_iso(q.get("resume_at"))
            if (ra is None or ra > self.clock() or q.get("suspended")
                    or p["state"] == "paused" or not p["settings"]["auto_resume"]):
                self.flow.pause(q.get("reason") or "額度用盡（平台重啟前記錄的）", q.get("since"),
                                provider=q.get("provider", self.flow.provider), agent=q.get("agent"))
                if self.flow.paused:
                    q["pause_count"] = self.flow.pause_count
                    self._save()

    # ── 設置 ────────────────────────────────────────────
    def check_settings(self, s: dict, n_keys: int) -> dict:
        if s is None:
            s = {}
        if not isinstance(s, dict):
            raise PlanError(400, "設置格式不對")
        maxp = int(self.flow.cfg.max_parallel)

        def int_in(name, lo, hi, default):
            v = s.get(name, default)
            if v in (None, ""):
                return default
            if type(v) is not int or not lo <= v <= hi:
                raise PlanError(400, f"{name} 應是 {lo} 到 {hi} 之間的整數")
            return v

        def flag(name):
            v = s.get(name, True)
            if not isinstance(v, bool):
                raise PlanError(400, f"{name} 應為開啟或關閉")
            return v
        out = {
            "max_items": int_in("max_items", 1, 1000, n_keys),
            "parallel": int_in("parallel", 1, maxp, maxp),
            "ruling_mode": s.get("ruling_mode") or "ai",
            "auto_freeze": flag("auto_freeze"),
            "add_to_screen": flag("add_to_screen"),
            "auto_resume": flag("auto_resume"),
            "auto_retry": flag("auto_retry"),
            "resume_interval_min": int_in("resume_interval_min", 1, 24 * 60, int(self.d.get("resume_interval_minutes", 30))),
            "max_failures": int(self.d.get("auto_resume_max_failures", 5)),
            "window_limit": int_in("window_limit", 1, 1000, None),
            "window_hours": int_in("window_hours", 1, 48, int(self.d.get("window_hours", 5))),
        }
        mode = s.get("symbol_mode") or "original"
        known = sorted(getattr(self.flow, "symbols", None) or {})
        if not isinstance(mode, str) or mode not in ("original", "all", *known):
            raise PlanError(400, "試跑品種只能是按原意、系統已接入的品種或全部品種各一份")
        out["symbol_mode"] = mode
        if not isinstance(out["ruling_mode"], str) or out["ruling_mode"] not in gst.RULING_MODES:
            raise PlanError(400, "未決問題處理方式只能是「等我裁定」或「AI 補完」")
        try:
            out["hours"] = check_hours(s.get("hours"))
        except ValueError as e:
            raise PlanError(400, str(e)) from None
        try:
            out["models"] = check_models(s.get("models"))
        except gst.ImportError_ as e:
            raise PlanError(400, str(e)) from None
        # Optional native origin mapping. The trusted Inbox key remains the source
        # of truth; this only carries its predeclared family identity into freeze.
        if "origin_family_ids" in s:
            mapping = s.get("origin_family_ids")
            invalid = not isinstance(mapping, dict) or len(mapping) > 1000
            if not invalid:
                for key, value in mapping.items():
                    try:
                        expected = family_id_for_key(key)
                    except ValueError:
                        invalid = True
                        break
                    if (not isinstance(value, str)
                            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}", value)
                            or value != expected):
                        invalid = True
                        break
            if invalid:
                raise PlanError(400, "origin_family_ids 必須是收件庫 key 到 family_id 的有效映射")
            out["origin_family_ids"] = dict(mapping)
        if "source_fingerprints" in s:
            fingerprints = s.get("source_fingerprints")
            if (not isinstance(fingerprints, dict) or len(fingerprints) > 1000
                    or any(not isinstance(key, str) or not isinstance(value, str)
                           or not re.fullmatch(r"[0-9a-f]{64}", value)
                           for key, value in fingerprints.items())):
                raise PlanError(400, "source_fingerprints 必須是收件庫 key 到 SHA-256 的映射")
            out["source_fingerprints"] = dict(fingerprints)
        return out

    # ── 操作 ────────────────────────────────────────────
    def create(self, keys, settings: dict | None, *, delivery_id: str | None = None) -> dict:
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
            raise PlanError(400, "沒有選擇想法")
        keys = list(dict.fromkeys(keys))
        with self._lock:
            cur = self.data.get("active")
            if cur and cur["state"] in ("running", "paused"):
                raise PlanError(409, "請先完成或取消目前的轉換計劃")
            s = self.check_settings(settings, len(keys))
            family_ids = s.get("origin_family_ids", {})
            if set(family_ids) - set(keys):
                raise PlanError(400, "origin_family_ids 只能包含本次計劃的收件庫 key")
            fingerprints = s.get("source_fingerprints", {})
            if set(fingerprints) - set(keys):
                raise PlanError(400, "source_fingerprints 只能包含本次計劃的收件庫 key")
            blocked = []
            source_errors = {}
            # Validate the full submitted batch before applying the max-item cap;
            # a blocked key must not be silently hidden among dropped selections.
            for key in keys:
                try:
                    source = self.source(key)
                    dep = self._dependency(source)
                except Exception as exc:
                    source_errors[key] = f"讀取策略來源失敗：{exc}"
                    continue
                if source.get("review_reason"):
                    raise PlanError(409, f"原稿待核實，{key} 暫不可轉換。{source['review_reason']}")
                if dep.get("blocked"):
                    blocked.append(key)
            if blocked:
                raise PlanError(409, f"{dependencies.COT_LABEL}：已拒絕 {len(blocked)} 個需 COT 的想法（{', '.join(blocked[:8])}）")
            now = self.clock()
            plan = {"id": "p" + now.strftime("%Y%m%d-%H%M%S-%f"), "created": _iso(now), "state": "running", "settings": s,
                    "items": [], "starts": [], "quota": None, "finished": None, "note": "", "last_error": None}
            self._append_items(plan, keys[: s["max_items"]], self._symbols_for(s))
            for it in plan["items"]:
                if it["status"] == "pending" and it["key"] in source_errors:
                    self._dispatch_failed(it, source_errors[it["key"]])
            dropped = max(0, len(keys) - s["max_items"])
            if dropped:
                plan["note"] = f"選了 {len(keys)} 個，按「這一批最多轉幾個」只取前 {s['max_items']} 個"
            self.data["active"] = plan
            self._set_quota_control(True)
            if delivery_id:
                self.data["last_drop_delivery"] = {"id": delivery_id, "plan": plan["id"]}
            self._save()
            self.tick()
            return {"ok": True, "plan": self._view(plan), "dropped": dropped}

    def enqueue(self, keys, *, delivery_id: str | None = None) -> dict:
        """投遞自動導入用：新想法追加進進行中（運行或暫停）的計劃；沒有就按預設設定建一個。

        依賴未接入數據（COT 等）的想法不追加、只回報；不因單個想法擋下整批。
        """
        keys = [k for k in dict.fromkeys(keys or []) if isinstance(k, str)]
        if not keys:
            return {"added": [], "blocked": [], "plan": None, "created": False}
        with self._lock:
            last = self.data.get("last_drop_delivery") or {}
            if delivery_id and last.get("id") == delivery_id:
                # 回執與新增項目同檔保存。投遞程序退出前未取走回執，也不另建或重開已取消的計畫。
                self._save()
                return {"added": [], "blocked": [], "plan": last["plan"], "created": False}
            ok, blocked, errors = [], [], {}
            for key in keys:
                try:
                    source = self.source(key)
                    dep = self._dependency(source)
                except Exception as exc:
                    errors[key] = f"讀取策略來源失敗：{exc}"
                    continue
                (blocked if source.get("review_reason") or dep.get("blocked") else ok).append(key)
            if errors:
                ok += list(errors)  # 進計劃後按現行流程記為失敗並留原因
            if not ok:
                return {"added": [], "blocked": blocked, "plan": None, "created": False}
            cur = self.data.get("active")
            if cur and cur["state"] in ("running", "paused"):
                n = len(cur["items"])
                self._append_items(cur, ok)
                added = [it["key"] for it in cur["items"][n:]]
                for it in cur["items"][n:]:
                    if it["status"] == "pending" and it["key"] in errors:
                        self._dispatch_failed(it, errors[it["key"]])
                if delivery_id:
                    self.data["last_drop_delivery"] = {"id": delivery_id, "plan": cur["id"]}
                self._save()
                plan_id, created = cur["id"], False
            else:
                res = self.create(ok, {}, delivery_id=delivery_id)
                plan_id, created = res["plan"]["id"], True
                added = ok
        self.tick()
        return {"added": added, "blocked": blocked, "plan": plan_id, "created": created}

    def _symbols_for(self, settings) -> list:
        """試跑品種設定 → 每個想法要生成的品種清單；None＝按想法原意的品種。"""
        mode = (settings or {}).get("symbol_mode") or "original"
        if mode == "original":
            return [None]
        if mode == "all":
            return sorted(getattr(self.flow, "symbols", None) or {}) or [None]
        return [mode]

    def _existing_code(self, rec, sym):
        """這個想法在 sym（None＝原意品種）上已分配的代號：原代號的任務正是這個品種也算。"""
        if sym is None:
            return rec.get("code")
        code = self.store.variant(rec, sym).get("code")
        if code:
            return code
        primary = rec.get("code")
        if primary and (self._flow_state(primary) or {}).get("symbol") == sym:
            return primary
        return None

    def _append_items(self, plan, keys, symbols=(None,)):
        rec = self.store.read()["ideas"]
        have = {(it["key"], it.get("symbol")) for it in plan["items"]}
        for k in keys:
            for sym in symbols:
                if (k, sym) in have:
                    continue
                code = self._existing_code(rec.get(k) or {}, sym)
                item = {"key": k, "code": None, "status": "pending", "note": "", "added": _iso(self.clock()),
                        "started": None, "finished": None}
                if sym:
                    item["symbol"] = sym
                if code and (self.flow.root / code / gst.STATE_NAME).is_file():
                    item.update(code=code, status="skipped", note=f"已經轉換過（代號 {code}），沒有重複導入")
                elif sym:
                    why = self._trial_block(k, sym)
                    if why:
                        item.update(status="skipped", note=why)
                plan["items"].append(item)

    def _trial_block(self, key, sym):
        """換到別的品種生成前的把關：需 COT 的想法只按原品種生成。讀不到來源 ⟹ 交給導入時再查。"""
        try:
            src = self.source(key)
        except Exception:
            return None
        if not src or sym == src.get("symbol"):
            return None
        dep = self._dependency(src)
        if dep.get("label") == dependencies.COT_LABEL or dep.get("cot_binding") or src.get("cot_binding"):
            from .service import cot_trial_block
            return cot_trial_block(src.get("symbol"), sym)
        return None

    def pause(self, *, expected_id: str | None = None) -> dict:
        with self._lock:
            p = self._need_active(expected_id)
            p["state"] = "paused"
            self._save()
        return {"ok": True}

    def resume(self, *, expected_id: str | None = None) -> dict:
        with self._lock:
            p = self._need_active(expected_id)
            p["state"] = "running"
            q = p.get("quota") or {}
            if q.get("suspended"):
                q.update(suspended=False, failures=0)
            if self.flow.paused:
                self.flow.resume_queue()
                q.update(active=False, last_resume=_iso(self.clock()), ok_steps_at_resume=self._ok_steps(p))
                p["quota"] = q
            self._save()
        self.tick()
        return {"ok": True}

    def cancel(self, *, expected_id: str | None = None) -> dict:
        with self._lock:
            p = self._need_active(expected_id)
            self._sync(p)
            codes = []
            for it in p["items"]:
                if it["status"] == "pending":
                    note = "計劃取消時正在等候重試" if it.get("started") else "計劃取消時還沒開始"
                    it.update(status="cancelled", note=note, finished=_iso(self.clock()))
                elif it["status"] == "running" and it.get("code"):
                    codes.append(it["code"])
            if codes:
                try:
                    self.flow.cancel(codes)
                except FlowError:
                    pass
            for it in p["items"]:
                if it.get("code") in codes:
                    it.update(status="cancelled", note="計劃取消時正在轉換，已叫停", finished=_iso(self.clock()))
            p["state"] = "cancelled"
            p["finished"] = _iso(self.clock())
            self._archive(p)
            self._save()
        return {"ok": True}

    def _need_active(self, expected_id: str | None = None) -> dict:
        p = self.data.get("active")
        if not p or p["state"] not in ("running", "paused"):
            raise PlanError(400, "沒有進行中的轉換計劃")
        if expected_id is not None and p.get("id") != expected_id:
            raise PlanError(409, "轉換計劃已變更，請刷新後再試")
        return p

    def _archive(self, p):
        self.data["history"] = ([p] + [x for x in self.data["history"] if x.get("id") != p["id"]])[:20]
        self.data["active"] = None
        self._set_quota_control(False)

    # ── 推進 ────────────────────────────────────────────
    def _loop(self, tick_s):
        while not self._stop.wait(tick_s):
            try:
                self.tick()
            except Exception as e:                                  # noqa: BLE001 - 循環不能死
                sys.stderr.write(f"轉換計劃推進出錯：{type(e).__name__}: {e}\n")
                with self._lock:
                    if self.data.get("active"):
                        self.data["active"]["last_error"] = f"{type(e).__name__}: {e}"

    def shutdown(self, *, timeout: float | None = None) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        return self._thread is None or not self._thread.is_alive()

    def _flow_state(self, code) -> dict:
        st = gst.read(self.flow.root / code) if code else None
        if not st or not isinstance(st.get("state"), str):
            return {}
        return st

    def _ok_steps(self, p) -> int:
        n = 0
        for it in p["items"]:
            if it.get("code"):
                steps = self._flow_state(it["code"]).get("steps")
                if isinstance(steps, list):
                    n += sum(1 for s in steps if isinstance(s, dict) and s.get("outcome") == "ok")
        return n

    def _sync(self, p):
        auto_freeze = p["settings"]["auto_freeze"]
        for it in p["items"]:
            if (it["status"] in ("cancelled", "done", "skipped") or it.get("dispatch_blocked") or not it.get("code")
                    or (it["status"] == "pending" and not it.get("started"))):
                continue
            active = self.flow.is_active(it["code"])
            st = self._flow_state(it["code"])
            s = st.get("state")
            lab = gst.label(st) if st else "—"
            state_note = str(st.get("state_note") or "")
            new, note = it["status"], it.get("note", "")
            review_issue = gst.review_freeze_issue(st) if s == "freezable" else None
            if active:
                new, note = "running", lab
            elif s == "interrupted" and st.get("recovery_hold"):
                new, note = "waiting", state_note
            elif s == "cancelled" or state_note.endswith("已取消排隊"):
                new, note = "cancelled", "在策略生成頁被取消"
            elif review_issue:
                new, note = "waiting", "抽查待核實：" + review_issue
            elif s == "frozen" or (s == "freezable" and not auto_freeze):
                new, note = "done", lab
                if s == "frozen" and p["settings"]["add_to_screen"]:
                    self.store.add_screen(it["code"])
            elif s == "freezable":
                new, note = "waiting", f"可凍結（自動凍結沒成功：{state_note}）"
            elif s in ("skipped", "eliminated"):
                new, note = "skipped", state_note or lab
            elif self.flow.ai_will_advance(st):
                # AI 補完模式停住的任務由生成流程自動推進（補規則／重寫／重試），不算等你處理或失敗
                new, note = "running", "AI 自動處理中：" + lab + ("：" + state_note if state_note else "")
            elif s in WAITING_STATES:
                new, note = "waiting", lab + ("：" + state_note if state_note else "")
            elif s in FAILED_STATES:
                new, note = "failed", lab + ("：" + state_note if state_note else "")
                if st.get("retry_plan_id") and st["retry_plan_id"] == p["id"] and self.flow.can_auto_retry(st):
                    new, note = "pending", "等待隊尾重試，上次" + note
            elif s in RESTART_STATES:
                if new not in TERMINAL:
                    new, note = "running", lab + "（等重新排上）"
            elif not s:
                new, note = "failed", "找不到這筆策略的流程狀態，無法繼續生成"
            elif s in gst.ACTIVE:
                # The state may have been read just after a concurrent manual start.
                if self.flow.is_active(it["code"]):
                    new, note = "running", lab
                else:
                    new, note = "failed", "策略流程仍記為執行中，但生成隊列已沒有這筆任務"
            else:
                new, note = "waiting", f"策略流程狀態待核實（{s}）"
            if new != it["status"] or note != it.get("note"):
                it["status"], it["note"] = new, note[:600]
                if new in TERMINAL and not it.get("finished"):
                    it["finished"] = _iso(self.clock())
                elif new not in TERMINAL:
                    it["finished"] = None

    def _quota(self, p, now):
        s = p["settings"]
        q = p.get("quota")
        if self.flow.paused:
            if not q or not q.get("active") or q.get("pause_count") != self.flow.pause_count:
                ok = self._ok_steps(p)
                prev = q or {}
                failures = 0
                provider = self.flow.pause_provider or self.flow.provider
                agent = self.flow.pause_agent
                if (prev.get("provider") == provider and prev.get("agent") == agent and prev.get("last_resume")
                        and prev.get("ok_steps_at_resume") == ok):
                    failures = int(prev.get("failures") or 0) + 1
                reason = self.flow.pause_reason or "額度用盡"
                since = _parse_iso(self.flow.pause_since) or now
                reset = parse_reset(reason, since)
                wait = timedelta(minutes=s["resume_interval_min"])
                resume_at = (reset + MARGIN) if reset else since + wait
                if failures:
                    resume_at = max(resume_at, since + min(wait * (2 ** failures), timedelta(hours=MAX_BACKOFF_H)))
                q = {"active": True, "provider": provider, "agent": agent,
                     "pause_count": self.flow.pause_count, "since": self.flow.pause_since or _iso(now),
                     "reason": reason[:500], "reset_parsed": reset is not None, "resume_at": _iso(resume_at),
                     "failures": failures, "suspended": failures >= s["max_failures"],
                     "last_resume": prev.get("last_resume"), "ok_steps_at_resume": prev.get("ok_steps_at_resume")}
                p["quota"] = q
            if s["auto_resume"] and not q.get("suspended") and p["state"] == "running":
                ra = _parse_iso(q.get("resume_at"))
                if ra and now >= ra:
                    self.flow.resume_queue()
                    q.update(active=False, last_resume=_iso(now), ok_steps_at_resume=self._ok_steps(p), auto_resumed=True)
        elif q and q.get("active"):
            q.update(active=False, last_resume=_iso(now), ok_steps_at_resume=self._ok_steps(p))   # 用戶手動恢復了

    def gate(self, p, now) -> str | None:
        """現在不能啟動新任務的原因（None = 可以）。"""
        s = p["settings"]
        if s.get("hours"):
            loc = now.astimezone(self.local_tz) if self.local_tz else now.astimezone()
            if not in_hours(s["hours"], loc):
                return f"不在允許的鐘點（{s['hours']}，本機時間）"
        if s.get("window_limit"):
            q = p.get("quota") or {}
            window_start = now - timedelta(hours=s["window_hours"])
            last_resume = _parse_iso(q.get("last_resume"))
            starts = map(_parse_iso, p.get("starts") or [])
            n = sum(1 for t in starts if t is not None and t > window_start
                    and (last_resume is None or t >= last_resume))
            if n >= s["window_limit"]:
                return f"這個額度窗口已啟動 {n} 個（上限 {s['window_limit']}），等窗口過去或額度重置"
        return None

    def tick(self) -> None:
        with self._lock:
            p = self.data.get("active")
            if not p:
                return
            now = self.clock()
            before = json.dumps(p, sort_keys=True, ensure_ascii=False)
            self._sync(p)
            with getattr(self.flow, "_cv", nullcontext()):
                self._quota(p, now)
            admitted = getattr(self.flow, "_admission_allows", lambda: True)
            p["gate"] = None if admitted() else "正在準備維護，暫停排入生成任務"
            if p["state"] == "running" and not self.flow.paused and not p["gate"]:
                active = sum(1 for it in p["items"] if it.get("code") and self.flow.is_active(it["code"]))
                cap = p["settings"]["parallel"] - active
                for it in p["items"]:
                    if cap <= 0 or self.flow.paused:
                        break
                    if it["status"] == "running" and it.get("code") and not self.flow.is_active(it["code"]):
                        state = self._flow_state(it["code"]).get("state")
                        if state not in RESTART_STATES:
                            continue
                        if not admitted():
                            break
                        if self._start(it):
                            cap -= 1
                        elif state == "imported" and it.get("started") in p["starts"]:
                            # Recovered an intent saved before enqueue. A rejection refunds that launch.
                            p["starts"].remove(it["started"])
                            it["started"] = None
                g = self.gate(p, now)
                p["gate"] = g
                if not g:
                    for it in p["items"]:
                        if cap <= 0 or self.flow.paused:
                            break
                        if it["status"] == "pending" and not it.get("started"):
                            if not admitted() or self.gate(p, now):
                                break
                            if self._import_and_start(p, it, now):
                                cap -= 1
                for it in p["items"]:
                    if cap <= 0 or self.flow.paused:
                        break
                    if it["status"] == "pending" and it.get("started"):
                        if not admitted():
                            break
                        if self._start(it, retry=True):
                            cap -= 1
            if all(it["status"] in TERMINAL for it in p["items"]) and p["state"] in ("running", "paused"):
                p["state"] = "done"
                p["finished"] = _iso(now)
                self._archive(p)
                self._save()
                return
            if json.dumps(p, sort_keys=True, ensure_ascii=False) != before:
                self._save()

    def _dispatch_failed(self, it, note):
        it.update(status="failed", dispatch_blocked=True, note=note[:600], finished=_iso(self.clock()))
        return False

    def _start(self, it, *, retry=False) -> bool:
        if self._dispatch_source(it) is None:
            return False
        plan_id = self.data["active"]["id"]
        try:
            if retry:
                if not self.flow.retry_plan_item(it["code"], plan_id):
                    return False  # Another dispatch, cancellation or quota pause won the race. Sync on next tick.
            else:
                res = self.flow.start([it["code"]], plan_id=plan_id)["results"][it["code"]]
                if not res.get("ok") and not self.flow.is_active(it["code"]):
                    return self._dispatch_failed(it, res.get("error") or "生成任務沒能排上")
        except Exception as exc:  # One strategy can fail to enqueue without losing the remaining plan.
            if not self.flow.is_active(it["code"]):
                return self._dispatch_failed(it, f"生成任務未能排入隊列：{exc}")
        it.update(status="running", note="已排入生成隊列", finished=None)
        return True

    def _import_and_start(self, p, it, now) -> bool:
        key = it["key"]
        src = self._dispatch_source(it)
        if src is None:
            return False
        saved = self.store.read()["ideas"].get(key) or {}
        want = it.get("symbol") or src.get("symbol")
        variant = want if it.get("symbol") and it["symbol"] != src.get("symbol") else None
        code = self._existing_code(saved, want) if it.get("symbol") else saved.get("code")
        if variant is None and it.get("symbol") and not code:
            code = saved.get("code")
        existing_state = self._flow_state(code)
        if not existing_state:
            if not src.get("symbol") or not src.get("fingerprint"):
                return self._dispatch_failed(it, "策略來源缺少品種或指紋")
            expected_fingerprint = (p["settings"].get("source_fingerprints") or {}).get(key)
            if expected_fingerprint and src.get("fingerprint") != expected_fingerprint:
                return self._dispatch_failed(it, "收件庫來源指紋已變更，未導入策略")
            if not code:
                existing = {x.name for x in self.flow.root.iterdir()} if self.flow.root.is_dir() else set()
                try:
                    code = self.store.assign_code(key, existing | set(self.flow.reserved), symbol=variant)
                except ValueError as exc:
                    return self._dispatch_failed(it, f"分配策略代號失敗：{exc}")
            it["code"] = code
            s = p["settings"]
            import_item = {
                "filename": f"{code}.md",
                "code": code, "symbol": src["symbol"],
                "auto_freeze": s["auto_freeze"], "ruling_mode": s["ruling_mode"], "models": s["models"],
                "auto_retry": s["auto_retry"],
                "origin": {"kind": "收件庫", "key": key, "path": src.get("path"), "fingerprint": src["fingerprint"],
                           "plan": p["id"], "title": str(src.get("title") or "")[:300]}
            }
            if variant:
                import_item["symbol"] = variant
                import_item["origin"]["symbol_from"] = src.get("symbol")
            family_id = (s.get("origin_family_ids") or {}).get(key)
            if family_id:
                import_item["origin"]["family_id"] = family_id
            # Native Inbox always installs the trusted resolver on Flow. Keep the
            # legacy callback shape for isolated PlanManager users and test doubles
            # that have no resolver; it cannot bypass the native authority path.
            if callable(getattr(self.flow, "inbox_source_resolver", None)):
                import_item["source_ref"] = {"key": key, "fingerprint": src["fingerprint"]}
                if variant:
                    import_item["source_ref"]["symbol"] = variant
            else:
                import_item["text"] = src.get("text")
                # This standalone callback has no authoritative inbox identity;
                # don't stamp one that Flow correctly requires a source_ref for.
                import_item["origin"] = {"kind": "plan_callback", "plan": p["id"],
                                         "title": (src.get("title") or "")[:300]}
            try:
                r = self.flow.import_items([import_item])
            except Exception as exc:
                return self._dispatch_failed(it, f"導入失敗：{exc}")
            res = r["results"][0]
            if not res.get("ok"):
                return self._dispatch_failed(it, "導入失敗：" + str(res.get("error")))
            self.store.record_import(key, code=code, fingerprint=src["fingerprint"], plan=p["id"],
                                     source_path=src.get("path") or "", symbol=variant)
        else:
            it["code"] = code
            origin = existing_state.get("origin")
            if (not isinstance(origin, dict) or origin.get("key") != key
                    or (it.get("symbol") and existing_state.get("symbol") != want)):
                return self._dispatch_failed(it, f"策略代號 {code} 已被其他任務使用")
            done = self.store.variant(saved, variant) if variant else saved
            if not done.get("imported_at"):
                self.store.record_import(key, code=code, fingerprint=origin.get("fingerprint"),
                                         plan=origin.get("plan"), source_path=origin.get("path") or "",
                                         symbol=variant)

        # 先保存啟動時間和代號。此後即使在入隊前後退出，也由續跑分支使用同一筆記錄。
        previous = it.copy()
        starts = p.get("starts") or []
        stamp = _iso(now)
        it.update(status="running", started=stamp)
        p["starts"] = (starts + [stamp])[-1000:]
        try:
            self._save()
        except OSError:
            it.update(previous)
            p["starts"] = starts
            raise
        if self._start(it):
            return True
        # No worker accepted this launch. It must not spend a slot in the quota window.
        p["starts"] = starts
        it["started"] = None
        return False

    @staticmethod
    def _dependency(source):
        result = source.get("dependency")
        if isinstance(result, dict) and type(result.get("blocked")) is bool:
            return result
        return dependencies.classify_manual(source.get("text", ""))

    def _dispatch_source(self, item):
        """Recheck the authoritative source, including its dependencies, before dispatch."""
        try:
            source = self.source(item["key"])
            result = self._dependency(source)
        except KeyError:
            self._dispatch_failed(item, "收件庫裡找不到這個想法或對應的來源資料")
            return None
        except Exception as exc:
            self._dispatch_failed(item, f"讀取策略來源失敗：{exc}")
            return None
        if source.get("review_reason"):
            item.update(status="waiting", dispatch_blocked=True, note=f"原稿待核實，{source['review_reason']}",
                        finished=_iso(self.clock()))
            return None
        if not result.get("blocked"):
            return source
        note = f"{result.get('label') or dependencies.COT_LABEL}：{result.get('reason') or '來源條件依賴 COT'}"
        item.update(status="waiting", dispatch_blocked=True, note=note, finished=_iso(self.clock()))
        return None

    # ── 讀 ──────────────────────────────────────────────
    def status(self) -> dict:
        with self._lock:
            p = self.data.get("active")
            history = self.data.get("history") or []
            return {"plan": self._view(p) if p else None,
                    "last": self._view(history[0]) if history else None}

    def _view(self, p, brief: bool = False) -> dict:
        by = {}
        for it in p["items"]:
            by[it["status"]] = by.get(it["status"], 0) + 1
        out = {"id": p["id"], "created": p["created"], "state": p["state"], "finished": p.get("finished"),
               "settings": p["settings"], "note": p.get("note") or "", "counts": by, "total": len(p["items"]),
               "gate": p.get("gate"), "last_error": p.get("last_error")}
        q = p.get("quota") or None
        if q:
            out["quota"] = {k: q.get(k) for k in ("active", "since", "reason", "reset_parsed", "resume_at", "failures",
                                                  "suspended", "last_resume")}
        if not brief:
            labels, steps = {}, {}
            for it in p["items"]:
                if it.get("code"):
                    state = self._flow_state(it["code"])
                    if state:
                        issue = gst.review_freeze_issue(state) if state.get("state") == "freezable" else None
                        label = "抽查待核實" if issue else gst.label(state)
                        verify = state.get("verify") or {}
                        if (state.get("state") in ("freezable", "frozen") and isinstance(verify, dict)
                                and verify.get("passed") is True and verify.get("n_trades") == 0):
                            label += " · 待優化"
                        labels[it["code"]] = label
                        if it["status"] == "running":
                            steps[it["code"]] = gst.label(state)
            out["items"] = [{**it, "status_label": ("等待重試" if it["status"] == "pending" and it.get("started")
                                                    else ITEM_LABEL.get(it["status"], it["status"])),
                             "strategy_label": labels.get(it.get("code")),
                             "step_label": steps.get(it.get("code"))} for it in p["items"]]
            done = [it for it in p["items"] if it["status"] in TERMINAL and it.get("finished")]
            out["recent"] = sorted(done, key=lambda x: x["finished"], reverse=True)[:8]
        return out
