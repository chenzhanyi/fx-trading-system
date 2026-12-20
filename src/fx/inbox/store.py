"""收件庫的用戶記錄 `strategies/_收件庫.json`（入庫的小文件）與策略代號生成。

鍵是「視頻 ID:想法號」（例如 `-RTpm9ZNV-M:I01`）；值：標記、對應的策略代號、導入時間、導入時的內容指紋。
重新掃描只重建索引，不碰這個文件：標記不會丟。代表文件內容變了（指紋和導入時不同）由頁面提示。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

STORE_NAME = "_收件庫.json"
MARKS = {"todo": "要做", "skip": "不做", "maybe": "待定"}
KEY_RE = re.compile(r"(?:[A-Za-z0-9_-]{11}|doc-[0-9a-f]{10}):I\d{1,3}")
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
_lock = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm_id(vid: str) -> str:
    c = re.sub(r"[^a-z0-9]+", "_", vid.lower()).strip("_")
    return re.sub(r"_+", "_", c) or "x"


def code_for(key: str, taken: dict[str, str] | set[str] = frozenset()) -> str:
    """視頻 ID + 想法號 → 策略代號，例如 `yt_rtpm9znv_m_3f2a_i01`。

    視頻 ID 含大寫、`-`、`_`，規整成小寫加底線後可能撞名（`aB-c` 與 `ab_c`），所以一律帶上原 ID 的確定性短哈希；
    萬一短哈希也撞上別的鍵已佔用的代號，就逐步加長哈希。同一個鍵永遠得到同一個代號（收件庫記錄裡另存映射）。
    `taken`：代號 → 佔用它的鍵（或代號集合，視為被未知的鍵佔用）。
    """
    vid, iid = key.rsplit(":", 1)
    if vid.startswith("doc-"):
        base, h = "doc", vid[4:]
    else:
        base, h = "yt_" + norm_id(vid), hashlib.sha1(vid.encode("utf-8")).hexdigest()
    for n in (4, 6, 8, 10, 12):
        code = f"{base}_{h[:n]}_{iid.lower()}"
        if len(code) > 48:
            code = f"{base[:48 - n - len(iid) - 2]}_{h[:n]}_{iid.lower()}"
        owner = taken.get(code) if isinstance(taken, dict) else (None if code not in taken else "")
        if code not in taken or owner == key:
            return code
    raise ValueError(f"給 {key} 生成不出不撞名的代號")


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)

    def read(self) -> dict:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}
        if not isinstance(d, dict):
            d = {}
        d.setdefault("version", 1)
        if not isinstance(d.get("ideas"), dict):
            d["ideas"] = {}
        if not isinstance(d.get("screen_list"), list):
            d["screen_list"] = []
        return d

    def _write(self, d: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def update(self, fn):
        with _lock:
            d = self.read()
            out = fn(d)
            self._write(d)
            return out

    def set_marks(self, keys: list[str], mark: str | None) -> int:
        if mark is not None and mark not in MARKS:
            raise ValueError("標記只能是要做、不做、待定或清除")

        def f(d):
            n = 0
            for k in keys:
                rec = d["ideas"].setdefault(k, {})
                if mark is None:
                    rec.pop("mark", None)
                    rec.pop("marked_at", None)
                else:
                    rec["mark"], rec["marked_at"] = mark, now_iso()
                if not rec:
                    d["ideas"].pop(k, None)
                n += 1
            return n
        return self.update(f)

    def taken_codes(self, d: dict | None = None) -> dict[str, str]:
        d = d or self.read()
        taken = {r["code"]: k for k, r in d["ideas"].items() if isinstance(r, dict) and r.get("code")}
        for k, r in d["ideas"].items():                  # 另一品種的試跑版本也佔代號
            for v in ((r.get("variants") or {}).values() if isinstance(r, dict) else ()):
                if isinstance(v, dict) and v.get("code"):
                    taken.setdefault(v["code"], k)
        # 退回未生成的想法，舊代號仍算佔用：重新生成時換新代號，不與已封存的歷史混在一起
        for k, r in d["ideas"].items():
            for old in (r.get("released") or []) if isinstance(r, dict) else []:
                if isinstance(old, dict) and old.get("code"):
                    taken.setdefault(old["code"], "")   # 佔用者記為空：連同一個鍵也不能取回
        return taken

    def release_import(self, key: str, *, reason: str, archive: str) -> str | None:
        """把已導入的想法退回「未生成」：清掉代號與導入記錄，舊代號記進 released 歷史（2026-11-23）。"""
        def f(d):
            rec = d["ideas"].get(key)
            if not isinstance(rec, dict) or not rec.get("code"):
                return None
            code = rec["code"]
            rec.setdefault("released", []).append({"code": code, "imported_at": rec.get("imported_at"),
                                                   "plan": rec.get("plan"), "released_at": now_iso(),
                                                   "reason": reason, "archive": archive})
            for field in ("code", "imported_at", "fingerprint", "plan", "source_file"):
                rec.pop(field, None)
            if code in d.get("screen_list", []):
                d["screen_list"].remove(code)
            return code
        return self.update(f)

    @staticmethod
    def variant(rec: dict, symbol: str) -> dict:
        """想法在「非原意品種」上的試跑版本記錄（沒有就是空 dict）。"""
        v = ((rec or {}).get("variants") or {}).get(symbol)
        return v if isinstance(v, dict) else {}

    def assign_code(self, key: str, existing_dirs: set[str], *, symbol: str | None = None) -> str:
        """給鍵分配（或取回已分配的）代號並記下映射。

        symbol：在不是想法原意品種上試跑時傳入，代號＝原代號規則加品種後綴（例如 `…_i01_xau`），記在 variants 下；
        同一想法、同一品種永遠得到同一個代號，各自獨立生成、調參、篩選。
        """
        def f(d):
            rec = d["ideas"].setdefault(key, {})
            taken = self.taken_codes(d)
            for name in existing_dirs:
                taken.setdefault(name, "")
            if symbol:
                v = rec.setdefault("variants", {}).setdefault(symbol, {})
                if v.get("code"):
                    return v["code"]
                norm = re.sub(r"[^a-z0-9]", "", symbol.lower())
                base = rec.get("code") or code_for(key, taken)
                # 先沿用三碼，再試完整代號與序號。同一想法的其他品種也佔用代號。
                n = 0
                while True:
                    serial = f"_{n}" if n > 1 else ""
                    suffix = "_" + norm[:3 if n == 0 else 46 - len(serial)] + serial
                    code = base[:48 - len(suffix)] + suffix
                    if code not in taken:
                        break
                    n += 1
                v["code"] = code
                return code
            if rec.get("code"):
                return rec["code"]
            code = code_for(key, taken)
            rec["code"] = code
            return code
        return self.update(f)

    def record_import(self, key: str, *, code: str, fingerprint: str, plan: str | None, source_path: str,
                      symbol: str | None = None) -> None:
        def f(d):
            rec = d["ideas"].setdefault(key, {})
            target = rec.setdefault("variants", {}).setdefault(symbol, {}) if symbol else rec
            target.update({"code": code, "imported_at": now_iso(), "fingerprint": fingerprint, "plan": plan,
                           "source_file": source_path})
        self.update(f)

    def add_screen(self, code: str) -> None:
        def f(d):
            if code not in d["screen_list"]:
                d["screen_list"].append(code)
        self.update(f)
