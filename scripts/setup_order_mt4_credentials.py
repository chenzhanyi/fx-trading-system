#!/usr/bin/env python3
"""備案：由用戶自己在終端機執行，把下單 MT4 的密碼寫進 Windows 上的啟動設定（主流程是複製 accounts.dat）。

只在「複製來的 accounts.dat 登不進去」（終端日誌出現 login … failed）時用。
- 密碼用 getpass 讀入；不進命令列參數、不印、不記日誌。遠端 PowerShell 讀不了 stdin，所以密碼寫進一個暫存資料檔：
  Mac 端在 0700 臨時目錄、權限 0600，上傳後立即刪除；遠端在只給 mt4ssh 的 tmp 目錄，腳本讀完第一件事就刪除。
- 遠端把 Password= 行寫進 %USERPROFILE%\\fx-order-mt4\\config\\fxorder-start.ini，並用 icacls 收緊為只有 mt4ssh 可讀寫。
- MT4 首次登入成功後通常會把帳戶（含密碼，若勾選保存）存進副本的 config\\accounts.dat；之後可用 --remove 把密碼行刪掉，
  重啟服務確認仍能登入；不能就再寫回。

用法：.venv/bin/python scripts/setup_order_mt4_credentials.py [--remove]
"""
from __future__ import annotations

import argparse
import getpass
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fx.data import config  # noqa: E402
from fx.live import order_mt4 as om  # noqa: E402
from fx.shadow.hosts import load_hosts  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--remove", action="store_true", help="刪掉啟動設定裡的密碼行")
    args = ap.parse_args(argv)
    st = config.settings()
    cfg = om.load_config(st)
    host = load_hosts(st).get(cfg.host)
    if host is None:
        sys.exit(f"工作站 {cfg.host} 未設定")
    payload = {"portable_subdir": cfg.portable_subdir, "remove": args.remove, "password": ""}
    if not args.remove:
        pw = getpass.getpass(f"帳號 {cfg.login}@{cfg.server} 的 MT4 密碼（不回顯）：")
        if not pw or any(ord(c) < 32 for c in pw):
            sys.exit("密碼為空或含控制字元")
        payload["password"] = pw
    remote = om.Remote(host)
    try:
        remote.install(("lockdir.ps1", "credential.ps1"))
        rc, out = remote.run_with_data("credential.ps1", payload, timeout=120)
    except (om.OrderMt4Error, subprocess.TimeoutExpired, OSError):
        rc, out = 1, ""
    finally:
        payload["password"] = None
    ok = "FXCRED done" in out and rc == 0
    print("完成：" + ("已刪除密碼行" if args.remove else "已寫入（重啟 mt4-order-demo 生效）") if ok
          else f"失敗（退出碼 {rc}）；遠端訊息已略去以免帶出敏感內容")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
