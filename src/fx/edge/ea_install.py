"""把總台推來的 MT4 檔案放進本機 MT4 的資料目錄（執行器以桌面帳戶身分跑，SSH 帳戶寫不進那裡）。

來源：<edge root>/ea/install/ 下的白名單檔名（ALLOWED）；.ex4 → MQL4\\Experts，.set → MQL4\\Presets。
唯讀行情版本獨立放在 <edge root>/ea/quotes/，只接受已核對過的升級組合。
目標終端：%APPDATA%\\MetaQuotes\\Terminal\\<hash>\\，取 origin.txt 指向 FXCM 安裝目錄的那些；都對不上而且只有一個
帶 MQL4 的資料目錄時就用它。內容相同不重寫；結果寫 <edge root>/state/ea_install.json。不刪任何檔、不碰其他 EA。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

ALLOWED = {"FxOrderEA.ex4": "Experts", "FxOrderEA.set": "Presets", "FxOrderEA.token": "Files"}
SECRET = {"FxOrderEA.token"}           # 不在結果裡記雜湊
ORIGIN_HINT = "fxcm metatrader 4"

# 只允許已驗收的完整行情版本成對升級。這裡的指紋對應實機編譯產物，不能用待安裝檔自證。
BRIDGE_102 = {
    "FxBridgeEA.mq4": "d7590b6baa643dbf7990e19042ffaefbfe3781b01a53e6f61939c893573979f5",
    "FxBridgeEA.ex4": "4a5d99b10bc158187f00d82ad36d09fc7f0270454469be3e975df9e2c46f3f6c",
}
BRIDGE_PREVIOUS = {
    "FxBridgeEA.mq4": "056eed04ab3a0bd1ec4599fbc7f61833fb2cccfb20b4efca21eaef481bb74e9d",
    "FxBridgeEA.ex4": "fc361fa681d8f16468e27152005142da8d4e2af406833666ef104667c5ce5ce7",
}
BRIDGE_VERSION = "1.04"
BRIDGE_RELEASE = {
    "FxBridgeEA.mq4": "c69c70cf559637cd9cbb31e22f8bcbe6b2d81bc72983fb07cdfc8318e0e2c381",
    "FxBridgeEA.ex4": "82993d95f8aa3db94fd50bec0000de83e583bcebf7f1f77196ab1747dae8fa96",
}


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


def _update_quotes(src: Path, terms: list[Path], out: dict) -> None:
    """只更新單一明確的 FXCM 終端。保留終端設定、其他 EA 及原始備份，不操作圖表。"""
    if len(terms) != 1 or ORIGIN_HINT not in _origin(terms[0]).lower():
        raise ValueError("行情更新需確認唯一的 FXCM 終端")
    terminal = terms[0]
    dst = terminal / "MQL4" / "Experts"
    for path in (terminal, dst.parent, dst, src, *(dst / n for n in BRIDGE_RELEASE),
                 *(src / n for n in BRIDGE_RELEASE)):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError("行情更新路徑不能是連結")
    if any(_sha(src / n) != digest for n, digest in BRIDGE_RELEASE.items()):
        raise ValueError("行情更新檔未通過核對")
    installed = {n: _sha(dst / n) for n in BRIDGE_RELEASE}
    if installed == BRIDGE_RELEASE:
        out["same"].extend(BRIDGE_RELEASE)
        out["bridge_version"] = BRIDGE_VERSION
        return
    if installed not in (BRIDGE_PREVIOUS, BRIDGE_102):
        versions = (BRIDGE_102, BRIDGE_PREVIOUS, BRIDGE_RELEASE)
        changed = [name for name, digest in installed.items() if all(v[name] != digest for v in versions)]
        reason = "、".join(changed) + " 未核對" if changed else "行情原始檔和編譯檔版本不一致"
        raise ValueError(f"{reason}，保留現有檔案")
    backup = Path(tempfile.mkdtemp(prefix="FxBridgeBackup-", dir=dst.parent))
    changed = []
    try:
        for n, digest in BRIDGE_RELEASE.items():
            shutil.copyfile(dst / n, backup / n)
            pending = backup / (n + ".new")
            shutil.copyfile(src / n, pending)
            if _sha(backup / n) != installed[n] or _sha(pending) != digest:
                raise ValueError("行情備份或更新檔驗證失敗")
        for n, digest in BRIDGE_RELEASE.items():
            if _sha(dst / n) != installed[n]:
                raise ValueError("行情檔案正在變更，已停止更新")
            os.replace(backup / (n + ".new"), dst / n)
            changed.append(n)
            if _sha(dst / n) != digest:
                raise ValueError("行情安裝後驗證失敗")
    except (OSError, ValueError):
        for n in reversed(changed):
            restore = backup / (n + ".restore")
            shutil.copyfile(backup / n, restore)
            os.replace(restore, dst / n)
        raise
    out["copied"].extend(changed)
    out["bridge_backup"] = backup.name
    out["bridge_version"] = BRIDGE_VERSION


def install_once(root: Path, appdata: Path | None = None) -> dict:
    if appdata is None and os.environ.get("APPDATA"):
        appdata = Path(os.environ["APPDATA"])
    src = Path(root) / "ea" / "install"
    out = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "copied": [], "same": [], "errors": [],
           "terminals": []}
    files = [src / n for n in sorted(ALLOWED) if (src / n).is_file()]
    quotes = Path(root) / "ea" / "quotes"
    update_quotes = any((quotes / n).is_file() for n in BRIDGE_RELEASE)
    if not files and not update_quotes:
        return out
    terms = terminal_dirs(appdata)
    out["terminals"] = [str(t) for t in terms]
    if not terms:
        out["errors"].append("找不到 MT4 資料目錄")
    elif update_quotes:
        try:
            _update_quotes(quotes, terms, out)
        except (OSError, ValueError) as e:
            out["errors"].append(f"FxBridgeEA：{e}")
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
    new_confirmation = False
    if res.get("bridge_version"):
        try:
            old = json.loads(state_file.read_text(encoding="utf-8"))
            new_confirmation = not isinstance(old, dict) or old.get("bridge_version") != res["bridge_version"]
        except (OSError, ValueError):
            new_confirmation = True
    if res["copied"] or res["errors"] or new_confirmation or not state_file.exists():
        try:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = state_file.with_name(state_file.name + ".tmp")
            tmp.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, state_file)
        except OSError:
            pass
    return res
