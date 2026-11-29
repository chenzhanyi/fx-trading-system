"""建置「fx-next 原引擎」第二後端的獨立 Python 環境（可重跑）。

- 用 ~/.local/bin/uv 與本機 uv 管理的 Python 3.11，在 .cache/fx-next-backend/venv 建 venv；
- 依上游 requirements.lock 安裝執行所需套件（只用 PyPI 官方源）；
- 寫 .cache/fx-next-backend/setup.json：lock 檔 sha256、Python 版本、已裝套件版本。

上游原始碼只讀；本腳本不改上游任何檔案，也不把上游裝進 venv（工作端以 PYTHONPATH=上游/src 載入）。
用法：.venv/bin/python scripts/setup_fx_next_backend.py [--force]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

PYPI = "https://pypi.org/simple"
PYTHON_REQUEST = "3.11"


def _uv() -> str:
    candidate = Path.home() / ".local" / "bin" / "uv"
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("uv")
    if not found:
        raise SystemExit("找不到 uv（預期在 ~/.local/bin/uv）")
    return found


def main(argv=None) -> int:
    from fx.external.fx_next_backend import backend_settings, lock_sha256

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--force", action="store_true", help="先刪除舊 venv 再重建")
    args = ap.parse_args(argv)
    cfg = backend_settings()
    upstream, py = cfg["upstream_root"], cfg["venv_python"]
    lock = upstream / "requirements.lock"
    if not lock.is_file():
        raise SystemExit(f"上游缺少 requirements.lock：{lock}")
    venv = py.parent.parent
    if args.force and venv.exists():
        shutil.rmtree(venv)
    uv = _uv()
    env = dict(os.environ, UV_INDEX_URL=PYPI, UV_PYTHON_DOWNLOADS="never")
    env.pop("UV_EXTRA_INDEX_URL", None)
    if not py.exists():
        subprocess.run([uv, "venv", "--python", PYTHON_REQUEST, str(venv)], check=True, env=env)
    subprocess.run([uv, "pip", "install", "--python", str(py), "--index-url", PYPI, "-r", str(lock)],
                   check=True, env=env)
    freeze = subprocess.run([uv, "pip", "freeze", "--python", str(py)], check=True, env=env,
                            capture_output=True, text=True).stdout.split()
    version = subprocess.run([str(py), "-c", "import sys;print(sys.version.split()[0])"], check=True,
                             capture_output=True, text=True).stdout.strip()
    record = {"created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "python": version, "lock_path": str(lock), "lock_sha256": lock_sha256(upstream),
              "index_url": PYPI, "packages": sorted(freeze)}
    out = venv.parent / "setup.json"
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
