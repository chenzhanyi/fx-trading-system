"""`fx edge run`：工作站執行器主程式（E1：只收行情、存寄件匣；不下單）。

- 單實例：<root>/run/edge.lock 檔案鎖（旁檔 edge.lock.pid 記 PID）；拿不到就退出。
- 起兩個伺服器：MT4 收行情（預設 127.0.0.1:80）與狀態埠（預設 127.0.0.1:8795）。
- 背景：每 periodic_every_s 秒跑 Receiver.periodic() 與寄件匣保留清理；每 status_every_s 秒寫狀態檔。
- 控制檔（<root>/run/）：hold 存在 ⟹ 啟動即退出碼 4、運行中每 ≤3 秒檢查到就乾淨退出碼 4；
  stop-request 存在 ⟹ 運行中看到就刪掉並乾淨退出碼 0（啟動時殘留的舊 stop-request 直接清掉）。
- 退出碼：0 正常停止／3 已有實例／4 設定錯誤或 hold／5 MT4 埠或狀態埠綁不上；其他致命錯誤走未捕獲例外（Python 預設 1）。
- 收 SIGTERM / SIGINT（Windows 另有 SIGBREAK = CTRL_BREAK_EVENT）⟹ 乾淨退出。
- edge.shadow.enabled（E2，預設關）：起並看管影子子進程 `python -m fx.edge shadow`（死了退避重啟 5→60 秒；
  執行器結束時先請求停止、terminate、10 秒後 kill）；主循環每 publish_every_s 秒跑一次發佈器
  （寄件匣只有執行器一個寫者）；狀態多一個 "shadow" 鍵。關閉時行為與 E1 完全相同。
- edge.packages.enabled（E3，預設關）：主循環每 packages_every_s 秒跑一次包管理器（fx.edge.package_manager：
  收件匣核驗、生效、退回、目標單）；狀態多一個 "packages" 鍵。關閉時不 import 它（也不載入 pandas），行為不變。
- edge.gateway.enabled（E4，預設關，要求包管理器開著）：執行器內的本機下單網關（fx.edge.gateway_host），v2 三條
  路徑交給它；主循環每 gateway_every_s 秒跑週期工作與回傳；狀態多一個 "gateway" 鍵。起不來 ⟹ 記注意事項，
  v2 照舊回 503，收行情照常。總開關 edge.gateway.send_enabled 開了但沒有令牌 ⟹ 照算不送。
"""
from __future__ import annotations

import errno
import os
import signal
import sys
import threading
import time
from pathlib import Path

from .filelock import FileLock, LockHeld
from .outbox import Outbox, OutboxError, atomic_write_json
from .server import StatusServer, build_status, make_edge_server
from .settings import EdgeConfig


CONTROL_CHECK_S = 1.0          # 控制檔檢查間隔（規格 ≤3 秒）
_PORT_BUSY_ERRNOS = {errno.EADDRINUSE, errno.EACCES, 10048, 10013}     # 後兩個是 Windows 的 WSAEADDRINUSE / WSAEACCES


EA_INSTALL_EVERY_S = 60.0


def _install_signals(stop: threading.Event) -> dict:
    if threading.current_thread() is not threading.main_thread():
        return {}
    old = {}

    def handler(*_):
        stop.set()
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                old[sig] = signal.signal(sig, handler)
            except (OSError, ValueError):
                pass
    return old


EXIT_CONFIG = 6          # 設定錯誤；與暫停（4）分開，面板才不會誤報成「主系統要求暫停」


def _shadow_status(ecfg: EdgeConfig, supervisor, publisher) -> dict:
    """狀態 JSON 的 "shadow" 段：子進程、發佈器、影子進程自己寫的狀態檔（讀不到就 null）。"""
    import json
    try:
        lane = json.loads(ecfg.shadow_status_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        lane = None
    return {"process": supervisor.summary(), "publisher": publisher.summary() if publisher else None,
            "lane": lane}


def run(ecfg: EdgeConfig, st: dict, *, symbols: dict | None = None, project_root: Path | None = None,
        stop: threading.Event | None = None, now=time.time, on_ready=None) -> int:
    """回傳碼：0 正常停止，3 已有實例在跑，4 暫停（hold），5 埠被佔用，6 設定錯誤（令牌、品種表等）。"""
    from ..bridge.httpd import ConfigError, load_token
    from ..bridge.receiver import BridgeConfig
    from ..data import config
    project_root = Path(project_root) if project_root is not None else config.ROOT
    stop = stop or threading.Event()
    ecfg.root.mkdir(parents=True, exist_ok=True)
    if ecfg.hold_file.exists():
        sys.stderr.write(f"執行器沒有啟動：存在暫停標記 {ecfg.hold_file}（fx edge release 可解除）\n")
        return 4
    lock = FileLock(ecfg.lock_file)
    try:
        lock.acquire(note=str(os.getpid()))
    except LockHeld:
        sys.stderr.write(f"執行器已在跑（{ecfg.lock_file}）\n")
        return 3
    old_sigs: dict = {}
    rc = 0
    edge_srv = status_srv = outbox = None
    supervisor = publisher = packages = gateway = None
    threads: list = []          # 已在 serve_forever 的伺服器
    try:
        bst = dict(st.get("bridge") or {})
        if ecfg.token_file:
            bst["token_file"] = ecfg.token_file
        try:
            token = load_token(bst, project_root)
        except ConfigError as e:
            sys.stderr.write(f"執行器沒有啟動：{e}\n")
            return EXIT_CONFIG
        bcfg = BridgeConfig.from_settings(bst, token=token)
        bcfg.bind, bcfg.port, bcfg.history_check = ecfg.bind, ecfg.mt4_port, False
        if not bcfg.symbol_map:
            sys.stderr.write("執行器沒有啟動：bridge.symbol_map 是空的\n")
            return EXIT_CONFIG
        try:
            ecfg.stop_file.unlink()          # 殘留的舊停止請求（上次沒跑著時留下的）不該殺掉這一次
        except OSError:
            pass
        outbox = Outbox(ecfg.outbox_dir, writer=True, retention_days=ecfg.retention_days, now=now)
        try:
            edge_srv = make_edge_server(bcfg, symbols if symbols is not None else config.symbols(), ecfg.live_dir,
                                        ecfg.bridge_state, outbox, bind=ecfg.bind, port=ecfg.mt4_port, now=now,
                                        workstation=ecfg.workstation)
            status_srv = StatusServer((ecfg.bind, ecfg.status_port), lambda: status())
        except OSError as e:
            if e.errno in _PORT_BUSY_ERRNOS:
                sys.stderr.write(f"執行器沒有啟動：埠 {ecfg.mt4_port} 或 {ecfg.status_port} 被其他程式佔用或無權綁定\n")
                return 5
            raise
        started = now()
        listen = {"mt4": f"{ecfg.bind}:{edge_srv.server_address[1]}",
                  "status": f"{ecfg.bind}:{status_srv.server_address[1]}"}
        startup_notes: list[str] = []
        prune_notes: list[str] = []

        if ecfg.shadow_enabled:
            from .publisher import Publisher
            from .shadow_lane import Supervisor, child_argv
            publisher = Publisher(ecfg.shadow_dir, outbox, now=now)
            supervisor = Supervisor(child_argv(ecfg.root, os.getpid(), ecfg.shadow_poll_seconds),
                                    stop_file=ecfg.shadow_stop_file,
                                    cwd=os.getcwd())

        if ecfg.packages_enabled:
            try:
                from .package_manager import from_config as _packages_from_config
                packages = _packages_from_config(ecfg, outbox, project_root=project_root, symbols=symbols, now=now)
            except Exception as e:      # noqa: BLE001 - 包管理器起不來不許拖垮執行器（收行情照常）
                startup_notes.append(f"包管理器沒有啟動：{type(e).__name__}: {e}")

        if ecfg.gateway_enabled:
            if packages is None:
                startup_notes.append("本機下單網關沒有啟動：包管理器沒有啟動")
            else:
                try:
                    from .gateway_host import from_config as _gateway_from_config
                    gateway = _gateway_from_config(ecfg, outbox, packages, project_root=project_root,
                                                   symbols=symbols, token_ok=bool(token), now=now)
                    edge_srv.gateway = gateway
                    if ecfg.gateway_send_enabled and not token:
                        startup_notes.append("下單總開關已開但沒有配置令牌：只算不送")
                except Exception as e:      # noqa: BLE001 - 網關起不來不許拖垮執行器（收行情照常，v2 回 503）
                    startup_notes.append(f"本機下單網關沒有啟動：{type(e).__name__}: {e}")
        gateway_notes: list[str] = []

        def status() -> dict:
            extra = list(startup_notes) + prune_notes + gateway_notes
            if publisher is not None:
                extra += publisher.warnings()
            if packages is not None:
                extra += packages.warnings()
            if supervisor is not None and supervisor.error:
                extra.append(supervisor.error)
            d = build_status(started_at=started, now=now(), listen=listen, rec=edge_srv.receiver,
                             outbox=outbox, disk_root=ecfg.root, edge_srv=edge_srv,
                             disk_warn_mib=ecfg.disk_warn_mib, controller_warn_s=ecfg.controller_warn_s,
                             extra_warnings=extra)
            if supervisor is not None:
                d["shadow"] = {**_shadow_status(ecfg, supervisor, publisher), "outbox_chain_ok": not bool(outbox.broken)}
            if ecfg.packages_enabled:
                d["packages"] = packages.summary() if packages is not None else {
                    "enabled": True, "error": "包管理器沒有啟動（見 warnings）"}
            if ecfg.gateway_enabled:
                d["gateway"] = gateway.summary() if gateway is not None else {
                    "enabled": True, "error": "本機下單網關沒有啟動（見 warnings）"}
            return d

        for name, srv in (("edge-mt4", edge_srv), ("edge-status", status_srv)):
            t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, name=name, daemon=True)
            t.start()
            threads.append(srv)
        old_sigs = _install_signals(stop)
        print(f"工作站執行器已啟動：MT4 → {listen['mt4']}；狀態 → http://{listen['status']}/edge/v1/status；"
              f"根目錄 {ecfg.root}" + ("；令牌已配置" if token else "；未配置令牌（只限本機）"), flush=True)
        if on_ready:
            on_ready(edge_srv, status_srv)
        last_periodic = last_status = last_ctl = last_publish = last_packages = last_gateway = 0.0
        last_ea = -1e9
        while not stop.wait(0.1):
            t = time.monotonic()
            if t - last_ctl >= CONTROL_CHECK_S:
                last_ctl = t
                if ecfg.hold_file.exists():
                    sys.stderr.write("偵測到暫停標記，執行器退出\n")
                    rc = 4
                    break
                if ecfg.stop_file.exists():
                    try:
                        ecfg.stop_file.unlink()
                    except OSError:
                        pass
                    rc = 0
                    break
                if supervisor is not None:
                    try:
                        supervisor.poll()
                    except Exception as e:      # noqa: BLE001 - 看管失敗不許讓執行器死
                        supervisor.error = f"看管影子進程出錯：{type(e).__name__}: {e}"
            if publisher is not None and t - last_publish >= ecfg.shadow_publish_every_s:
                last_publish = t
                try:
                    publisher.run_once()
                except Exception as e:          # noqa: BLE001 - run_once 自己會吞錯；這裡是最後一道
                    sys.stderr.write(f"影子發佈器出錯：{type(e).__name__}: {e}\n")
            if packages is not None and t - last_packages >= ecfg.packages_every_s:
                last_packages = t
                try:
                    packages.run_once()
                except Exception as e:          # noqa: BLE001 - run_once 自己會吞錯；這裡是最後一道
                    sys.stderr.write(f"包管理器出錯：{type(e).__name__}: {e}\n")
            if gateway is not None and t - last_gateway >= ecfg.gateway_every_s:
                last_gateway = t
                try:
                    gateway.tick()
                    gateway_notes[:] = gateway.warnings()
                except Exception as e:          # noqa: BLE001 - 網關週期工作不許讓執行器死
                    gateway_notes[:] = [f"本機下單網關週期工作出錯：{type(e).__name__}: {e}"]
            if t - last_periodic >= ecfg.periodic_every_s:
                last_periodic = t
                try:
                    edge_srv.receiver.periodic()
                except Exception as e:          # noqa: BLE001 - 後台工作不許讓主程式死
                    sys.stderr.write(f"接收端定期工作出錯：{type(e).__name__}: {e}\n")
                try:
                    res = outbox.prune()
                    prune_notes[:] = [f"已刪除過期且已確認的寄件匣分段 {', '.join(res['deleted'])}"] if res["deleted"] else []
                except (OutboxError, OSError) as e:
                    prune_notes[:] = [f"寄件匣清理失敗：{e}"]
            if t - last_ea >= EA_INSTALL_EVERY_S:
                last_ea = t
                try:
                    from .ea_install import run_and_record as _ea_install
                    _ea_install(Path(ecfg.root), Path(ecfg.root) / "state" / "ea_install.json")
                except Exception as e:          # noqa: BLE001 - 放檔失敗不許讓執行器死
                    sys.stderr.write(f"放置 MT4 檔案出錯：{type(e).__name__}: {e}\n")
            if t - last_status >= ecfg.status_every_s:
                last_status = t
                try:
                    atomic_write_json(ecfg.status_file, status())
                except OSError as e:
                    sys.stderr.write(f"寫狀態檔失敗：{e}\n")
        return rc
    finally:
        if supervisor is not None:
            try:
                supervisor.stop()
            except Exception as e:  # noqa: BLE001
                sys.stderr.write(f"停止影子進程出錯：{type(e).__name__}: {e}\n")
        for srv in (edge_srv, status_srv):
            if srv is not None:
                if srv in threads:               # 只對已在 serve_forever 的呼叫 shutdown，否則會一直等
                    srv.shutdown()
                srv.server_close()
        if edge_srv is not None:
            edge_srv.stop()
            edge_srv.receiver.close()
        if gateway is not None:
            try:
                gateway.close()
            except Exception as e:  # noqa: BLE001
                sys.stderr.write(f"關閉本機下單網關出錯：{type(e).__name__}: {e}\n")
        for sig, h in old_sigs.items():
            try:
                signal.signal(sig, h)
            except (OSError, ValueError):
                pass
        if outbox is not None:
            outbox.close()
        lock.release()
        print("工作站執行器已停止。", flush=True)
