#!/usr/bin/env python3
"""部署無介面下單 MT4 到 Windows 工作站（可重跑、可乾跑）。

步驟（遠端 PowerShell，經固定參數的 SSH）。stdin 一律不用（mt4ssh 的 SSH 會話裡 PowerShell 讀 stdin 會卡死）：
腳本與資料檔先上傳到 .fx-shadow-worker/order-mt4/tmp/，再 `powershell -File`；資料檔（含令牌）由腳本讀完即刪，
Mac 端的暫存檔在 0700 臨時目錄、上傳後即刪；tmp 目錄權限只給 mt4ssh。
1. 可攜副本：把安裝目錄的頂層檔案與 config、MQL4、Sounds、templates 複製到 %USERPROFILE%\\fx-order-mt4（已存在就跳過，
   --refresh-install 重抄）；不碰原安裝，不碰 Administer 的資料目錄。
2. 憑據：Administer 資料目錄的 config\\accounts.dat 原樣複製到副本 config（只讀來源、絕不寫回、不讀內容、不上傳；
   日誌只記 sha 前 8 位）；已存在就跳過，--refresh-accounts 重抄；--no-copy-accounts 不抄（改用 getpass 備案）。
3. 寫 MQL4\\Experts\\FxOrderEA.mq4、MQL4\\Presets\\FxOrderEA.set（含共享令牌，不印）、config\\fxorder-start.ini
   （Login、Server、自動交易、掛 EA；不含密碼）。
4. 用副本裡的 metaeditor.exe /portable /compile 編譯，回傳日誌；0 errors 且 .ex4 更新才算成功。

用法：
  .venv/bin/python scripts/deploy_order_mt4.py --plan       # 只在本機印出計劃（不連線）
  .venv/bin/python scripts/deploy_order_mt4.py --dry-run    # 連線做遠端檢查，不寫任何東西
  .venv/bin/python scripts/deploy_order_mt4.py              # 真的部署（先在選單列停 mt4-order-demo）
"""
from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fx.bridge.httpd import load_token  # noqa: E402
from fx.data import config  # noqa: E402
from fx.live import order_mt4 as om  # noqa: E402
from fx.shadow.hosts import load_hosts  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan", action="store_true", help="只在本機印出計劃與雜湊，不連線")
    ap.add_argument("--dry-run", action="store_true", help="遠端只檢查不寫")
    ap.add_argument("--refresh-install", action="store_true")
    ap.add_argument("--refresh-accounts", action="store_true")
    ap.add_argument("--no-copy-accounts", action="store_true")
    ap.add_argument("--timeout", type=float, default=600)
    args = ap.parse_args(argv)
    st = config.settings()
    cfg = om.load_config(st)
    ea = (ROOT / "mt4" / "FxOrderEA.mq4").read_bytes()
    token = load_token(st.get("bridge") or {}, config.ROOT)
    if not token:
        sys.exit("沒有共享令牌（FX_BRIDGE_TOKEN / bridge.token_file）：下單 EA 需要與網關相同的令牌")
    payload = om.deploy_payload(cfg, ea_source=ea, token=token, dry_run=args.dry_run or args.plan,
                                refresh_install=args.refresh_install, copy_accounts=not args.no_copy_accounts,
                                refresh_accounts=args.refresh_accounts)
    host = load_hosts(st).get(cfg.host)
    if host is None:
        sys.exit(f"工作站 {cfg.host} 未設定")
    remote = om.Remote(host)
    print(f"目標：{host.destination}  副本：%USERPROFILE%\\{cfg.portable_subdir}  帳號 {cfg.login}@{cfg.server}")
    print(f"EA 源碼 sha8={hashlib.sha256(ea).hexdigest()[:8]}；啟動設定：")
    print("  " + om.start_ini(cfg).replace("\r\n", "\n  "))
    if args.plan:
        cmd = host.command(*om.PS_EXE, f"{remote.win_tmp}\\deploy.ps1", f"{remote.win_tmp}\\data-0000000000000000.json")
        print(f"（--plan：不連線。會上傳 lockdir.ps1、deploy.ps1 與一個資料檔（{len(str(payload))} 字，含令牌，不顯示）到 "
              f"{om.REMOTE_TMP}/，再執行：{cmd[-1]}）")
        return 0
    try:
        remote.install(("lockdir.ps1", "deploy.ps1"))
        rc, out = remote.run_with_data("deploy.ps1", payload, timeout=args.timeout)
    except (om.OrderMt4Error, subprocess.TimeoutExpired, OSError) as exc:
        sys.exit(f"部署失敗：{om.redact(str(exc))}")
    lines = out.splitlines()
    for line in lines:
        print(om.redact(line))
    ok = any("DRYRUN-OK" in l for l in lines) if args.dry_run else any("COMPILE-OK" in l for l in lines)
    print("結果：" + ("成功" if ok and rc == 0 else f"失敗（退出碼 {rc}）"))
    return 0 if ok and rc == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
