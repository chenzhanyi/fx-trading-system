"""把總台推來的 MT4 檔案放進本機 MT4 的資料目錄（執行器以桌面帳戶身分跑，SSH 帳戶寫不進那裡）。

來源：<edge root>/ea/install/ 下的白名單檔名（ALLOWED）；.ex4 → MQL4\\Experts，.set → MQL4\\Presets。
目標終端：%APPDATA%\\MetaQuotes\\Terminal\\<hash>\\，取 origin.txt 指向 FXCM 安裝目錄的那些；都對不上而且只有一個
帶 MQL4 的資料目錄時就用它。內容相同不重寫；結果寫 <edge root>/state/ea_install.json。不刪任何檔、不碰其他 EA。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path

ALLOWED = {"FxOrderEA.ex4": "Experts", "FxOrderEA.set": "Presets", "FxOrderEA.token": "Files"}
SECRET = {"FxOrderEA.token"}           # 不在結果裡記雜湊
ORIGIN_HINT = "fxcm metatrader 4"


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _origin(d: Path) -> str:
    f = d / "origin.txt"
    try:
        raw = f.read_bytes()
    except OSError:
        return ""
    for enc in ("utf-16", "utf-8-sig", "mbcs" if os.name == "nt" else "latin-1"):
        try:
            return raw.decode(enc).strip()
        except (UnicodeDecodeError, LookupError):
            continue
    return ""


def terminal_dirs(appdata: Path | None) -> list[Path]:
    if appdata is None:
        return []
    base = appdata / "MetaQuotes" / "Terminal"
    try:
        cands = [d for d in base.iterdir() if d.is_dir() and (d / "MQL4").is_dir()]
    except OSError:
        return []
    hit = [d for d in cands if ORIGIN_HINT in _origin(d).lower()]
    if hit:
        return sorted(hit)
    return cands if len(cands) == 1 else []


def install_once(root: Path, appdata: Path | None = None) -> dict:
    if appdata is None and os.environ.get("APPDATA"):
        appdata = Path(os.environ["APPDATA"])
    src = Path(root) / "ea" / "install"
    out = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "copied": [], "same": [], "errors": [],
           "terminals": []}
    files = [src / n for n in sorted(ALLOWED) if (src / n).is_file()]
    if not files:
        return out
    terms = terminal_dirs(appdata)
    out["terminals"] = [str(t) for t in terms]
    if not terms:
        out["errors"].append("找不到 MT4 資料目錄")
    for t in terms:
        for f in files:
            dest = t / "MQL4" / ALLOWED[f.name] / f.name
            try:
                sha = _sha(f)
                tag = f.name if f.name in SECRET else f"{f.name}@{sha[:8]}"
                if dest.is_file() and _sha(dest) == sha:
                    out["same"].append(tag)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_name(dest.name + ".fxtmp")
                shutil.copyfile(f, tmp)
                os.replace(tmp, dest)
                out["copied"].append(f"{tag} → {dest}")
            except OSError as e:
                out["errors"].append(f"{f.name} → {dest}：{e}")
    return out


def run_and_record(root: Path, state_file: Path, appdata: Path | None = None) -> dict:
    res = install_once(root, appdata)
    if res["copied"] or res["errors"] or not state_file.exists():
        try:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = state_file.with_name(state_file.name + ".tmp")
            tmp.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, state_file)
        except OSError:
            pass
    return res
