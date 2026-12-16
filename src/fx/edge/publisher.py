"""E2 發佈器：把工作站影子帳本的新增行寫進寄件匣（設計 §10.2–10.3；協定 fx.edge.shadow_protocol v1）。

在執行器進程內跑（寄件匣只有一個寫者）。每條「有 .ready」的管道目錄 `<edge root>/shadow/<管道>/`：
- published.json（seed 寫入；格式固定）：
    {"v":1, "base":{"bars":N,"trades":N,"orders":N,"rejects":N,"skips":N},
     "config_sha256":…, "strategy_sha256":…, "status_sha256":…, "status_at": ISO 或 null}
- 有新行 ⟹ 先記 publish_inflight.json（這組的 base、目標行數與狀態文字）→ commit_bodies 切片 → 逐片
  append(shadow_commit) → 全部寫完才原子更新 published.json、刪 inflight。
  崩潰在中途 ⟹ 下次從舊 base 重發整組，且只發到 inflight 記下的目標行數：影子進程在這之間又寫了新行，
  重發的內容（含狀態文字）仍與崩潰前那組逐行相同（Mac 的重複判定要求「已原樣存在」，多出的行會被當成接不上；
  狀態若換成新的，Mac 重放核對會不符而停止併帳）。
  多出的行留到下一組。
- 沒新行、狀態文字變了、距上次發狀態 ≥ 30 秒（或從沒發過）⟹ 發 shadow_status。
- 停用（disabled）的管道照樣發佈：retire 要等最後的記錄送完。
任何錯誤只記在該管道的摘要裡，不拋給執行器主循環。只用標準庫（執行器進程不載入 pandas）。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path

from . import shadow_protocol as sp
from .outbox import OutboxError, atomic_write_json, iso, parse_iso

READY = ".ready"
DISABLED = "disabled"
PUBLISHED = "published.json"
INFLIGHT = "publish_inflight.json"
LEDGER = "ledger.sqlite3"
STATUS_MIN_INTERVAL_S = 30.0
ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")       # 與 fx.shadow.runner.ID_RE 相同（不 import runner：太重）


class PublishError(Exception):
    pass


def status_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ready_dirs(shadow_root: Path) -> list[Path]:
    """有 .ready 的管道目錄（不管有沒有停用）。名字不合法、是符號連結的略過。"""
    try:
        entries = sorted(Path(shadow_root).iterdir())
    except OSError:
        return []
    return [p for p in entries if ID_RE.fullmatch(p.name) and not p.is_symlink() and p.is_dir()
            and (p / READY).is_file()]


def read_published(path: Path) -> dict:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise PublishError("缺 published.json（seed 沒做完？），不發佈") from None
    except (OSError, ValueError) as e:
        raise PublishError(f"published.json 讀不了：{e}") from None
    if not isinstance(obj, dict) or obj.get("v") != 1:
        raise PublishError("published.json 版本不對（應為 v=1）")
    try:
        sp._check_counts(obj.get("base"))
    except sp.ProtocolError as e:
        raise PublishError(f"published.json 的 {e}") from None
    for key in ("config_sha256", "strategy_sha256"):
        if not isinstance(obj.get(key), str):
            raise PublishError(f"published.json 缺 {key}")
    if not isinstance(obj.get("status_sha256"), (str, type(None))):
        raise PublishError("published.json 的 status_sha256 必須是字串或 null")
    at = obj.get("status_at")
    if at is not None:
        try:
            parse_iso(at)
        except (TypeError, ValueError):
            raise PublishError("published.json 的 status_at 不是帶時區的 ISO 時刻") from None
    return obj


def _truncate(delta: dict, base: dict, target: dict, status: str | None) -> dict:
    """把增量截到 target 行數（重發崩潰前那一組用）。

    狀態文字也要用崩潰前那一組的（inflight 記下的）：影子在這之間又推進過，帳本現在的 status 是新行之後的
    持倉與帳戶，配上截短的行，Mac 重放核對必然「持倉或賬戶狀態不同」而停止併帳（kill -9 演練照出）。"""
    out = dict(delta)
    if status is not None:
        out["status"] = status
    out["bars"] = delta["bars"][:target["bars"] - base["bars"]]
    out["ledger"] = [r for r in delta["ledger"] if r[1] < target[r[0]]]
    out["skips"] = delta["skips"][:target["skips"] - base["skips"]]
    out["counts"] = dict(target)
    return out


def _read_inflight(path: Path, base: dict, counts: dict) -> tuple[dict, str | None] | None:
    """崩潰前記下的目標行數與狀態文字；與目前 base 不接、或超出帳本現有行數 ⟹ 作廢（回 None）。
    舊版 inflight 沒記狀態 ⟹ 狀態為 None（沿用帳本現在的狀態，即舊行為）。"""
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        if obj.get("base") != base:
            return None
        target = sp._check_counts(obj.get("counts"))
        status = obj.get("status")
        if not isinstance(status, (str, type(None))):
            return None
    except (OSError, ValueError, AttributeError, sp.ProtocolError):
        return None
    if any(not base[k] <= target[k] <= counts[k] for k in sp.COUNT_KEYS):
        return None
    return target, status


class Publisher:
    def __init__(self, shadow_root: Path, outbox, *, now=time.time,
                 status_min_interval_s: float = STATUS_MIN_INTERVAL_S,
                 max_bars: int = sp.MAX_CHUNK_BARS, max_bytes: int = sp.MAX_BODY_BYTES):
        self.root = Path(shadow_root)
        self.outbox = outbox
        self.now = now
        self.status_min_interval_s = float(status_min_interval_s)
        self.max_bars, self.max_bytes = max_bars, max_bytes
        self.pipelines: dict[str, dict] = {}
        self.last_run_at: str | None = None
        self.runs = 0
        self.last_error: str | None = None          # 整輪層級的錯誤（例如掃描本身失敗）

    # ── 每條管道 ──────────────────────────────────────────
    def _publish_one(self, d: Path) -> dict:
        name = d.name
        pub_path = d / PUBLISHED
        pub = read_published(pub_path)
        ledger = d / LEDGER
        if not ledger.is_file():
            raise PublishError("缺 ledger.sqlite3")
        base = pub["base"]
        try:
            delta = sp.snapshot_delta(ledger, base)
        except sqlite3.Error as e:
            raise PublishError(f"讀帳本失敗：{type(e).__name__}: {e}") from None
        if (delta["config_sha256"], delta["strategy_sha256"]) != (pub["config_sha256"], pub["strategy_sha256"]):
            raise PublishError("帳本的 config／策略雜湊與 published.json 不同（不是 seed 的那條管道），拒發")
        shrunk = [k for k in sp.COUNT_KEYS if delta["counts"][k] < base[k]]
        if shrunk:
            raise PublishError(f"帳本行數少於已發佈（{', '.join(shrunk)}），拒發")
        inflight_path = d / INFLIGHT
        inflight = _read_inflight(inflight_path, base, delta["counts"])
        target = None
        if inflight is not None:
            target, inflight_status = inflight
            delta = _truncate(delta, base, target, inflight_status)
        bodies = sp.commit_bodies(name, base, delta, max_bars=self.max_bars, max_bytes=self.max_bytes)
        st_sha = status_sha256(delta["status"])
        if bodies:
            if target is None:
                atomic_write_json(inflight_path, {"base": base, "counts": delta["counts"],
                                                  "status": delta["status"]})
            for body in bodies:
                self.outbox.append(sp.KIND_COMMIT, name, body, self.now())
            t = self.now()
            atomic_write_json(pub_path, {**pub, "base": delta["counts"], "status_sha256": st_sha,
                                         "status_at": iso(t)})
            try:
                inflight_path.unlink()
            except OSError:
                pass                      # 留著也無妨：base 已前進，下次讀到會作廢
            return {"published": "commit", "parts": len(bodies), "rows": {
                "bars": len(delta["bars"]), "ledger": len(delta["ledger"]), "skips": len(delta["skips"])},
                "base": delta["counts"]}
        stale = None
        if target is None and inflight_path.exists():
            try:
                old = json.loads(inflight_path.read_bytes())
                if old["counts"] == base and status_sha256(old["status"]) == pub["status_sha256"]:
                    stale = old
            except (ValueError, KeyError, TypeError):
                pass
        if target is not None or stale is not None:  # Empty or provably published group
            try:
                inflight_path.unlink()
            except OSError:
                pass
        if st_sha == pub.get("status_sha256"):
            return {"published": None, "base": base}
        t = self.now()
        if pub.get("status_at") is not None and t - parse_iso(pub["status_at"]) < self.status_min_interval_s:
            return {"published": None, "base": base, "status_pending": True}
        self.outbox.append(sp.KIND_STATUS, name, sp.status_body(name, base, delta, delta["status"]), t)
        atomic_write_json(pub_path, {**pub, "status_sha256": st_sha, "status_at": iso(t)})
        return {"published": "status", "base": base}

    def run_once(self) -> dict:
        """跑一輪；回傳本輪摘要。不拋例外（主循環不許死）。"""
        self.runs += 1
        self.last_run_at = iso(self.now())
        seen = set()
        try:
            dirs = ready_dirs(self.root)
            self.last_error = None
        except Exception as e:  # noqa: BLE001
            self.last_error = f"{type(e).__name__}: {e}"
            dirs = []
        for d in dirs:
            name = d.name
            seen.add(name)
            info = self.pipelines.setdefault(name, {"commits": 0, "parts": 0, "statuses": 0, "error": None,
                                                    "error_at": None, "last_publish_at": None, "base": None})
            try:
                res = self._publish_one(d)
                if (d / DISABLED).is_file():
                    from .shadow_retirement import finalize
                    finalize(d, self.outbox, self.now)
            except (PublishError, sp.ProtocolError, OutboxError, OSError, sqlite3.Error) as e:
                msg = str(e) if isinstance(e, PublishError) else f"{type(e).__name__}: {e}"
                info.update(error=msg, error_at=iso(self.now()))
                continue
            except Exception as e:  # noqa: BLE001 - 未預期的錯誤也只記下
                info.update(error=f"{type(e).__name__}: {e}", error_at=iso(self.now()))
                continue
            info.update(error=None, error_at=None, base=res.get("base"),
                        disabled=(d / DISABLED).exists(), status_pending=bool(res.get("status_pending")))
            if res["published"] == "commit":
                info["commits"] += 1
                info["parts"] += res["parts"]
                info["last_publish_at"] = iso(self.now())
            elif res["published"] == "status":
                info["statuses"] += 1
                info["last_publish_at"] = iso(self.now())
        for gone in set(self.pipelines) - seen:
            self.pipelines.pop(gone)
        return self.summary()

    def summary(self) -> dict:
        return {"last_run_at": self.last_run_at, "runs": self.runs, "error": self.last_error,
                "pipelines": {k: dict(v) for k, v in sorted(self.pipelines.items())}}

    def warnings(self) -> list[str]:
        out = [f"影子發佈器掃描失敗：{self.last_error}"] if self.last_error else []
        out += [f"影子管道 {k} 發佈失敗：{v['error']}" for k, v in sorted(self.pipelines.items()) if v.get("error")]
        return out
