#!/usr/bin/env python3
"""Mac 端：把工作站執行器 E1 部署到 Windows 工作站並遠端控制（plan / push / status / hold / release）。

不接受任意字串：遠端指令全是固定模板，只拼入 host 設定（remote_home/remote_root）、白名單內的相對路徑與 sha256；
子命令用白名單（argparse choices）。令牌只經 scp 檔案傳輸，不出現在命令列、yaml、日誌或錯誤訊息。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time  # noqa: F401  測試以 deploy_edge.time 打樁（退避睡眠）
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import yaml  # noqa: E402

from fx.bridge.httpd import ConfigError, load_token  # noqa: E402
from fx.data import config  # noqa: E402
from fx.shadow.hosts import load_hosts  # noqa: E402
import deploy_windows_client as dwc  # noqa: E402  傳輸層重試（run_transport）與後端安裝共用

EDGE_DIR = ".edge"
TOKEN_REL = f"{EDGE_DIR}/secret/bridge.token"
IN_USE_MARK = "FXEXEC_IN_USE"                          # 遠端換檔遇「檔案使用中」的回報記號
PACKAGE_PUB_REL = f"{EDGE_DIR}/secret/package_ed25519.pub"      # E3 策略包驗簽公鑰（私鑰只在 Mac）
OVERRIDE_REL = "config/edge.local.yaml"
EXEC_OUT = "FxExec.exe"
REMOTE_DIRS = ("config", "config/broker_rules", EDGE_DIR, f"{EDGE_DIR}/run", f"{EDGE_DIR}/secret")
# 本機檔 → 相對遠端根的路徑（固定表）。第二組存在才傳（可能還在被別人寫）。
STATIC_FILES = (("config/symbols.yaml", "config/symbols.yaml"),
                 # E2 影子進程的行情組裝（fx.shadow.compose）會讀：主 K 線政策、影子行情路由、
                 # 路由為 merged 時的斷檔點差規則（程式碼本身由 ① 後端整包 src/fx 送上去）
                 ("config/master_bars.yaml", "config/master_bars.yaml"),
                 ("config/shadow_feed_merge.yaml", "config/shadow_feed_merge.yaml"),
                 ("config/real03_gap_spread_v2.yaml", "config/real03_gap_spread_v2.yaml"),
                 # E3 包管理器核驗策略包時讀 probe.magics（探測用 magic，策略不得使用）
                 ("config/live_routing.yaml", "config/live_routing.yaml"),
                ("apps/EdgeExec/FxExec.cs", "FxExec.cs"),
                ("apps/EdgeExec/FxExec.manifest", "FxExec.manifest"),
                ("apps/EdgeExec/build.ps1", "build.ps1"))
OPTIONAL_FILES = (("apps/EdgeExec/Install-Edge.ps1", "Install-Edge.ps1"),
                  ("apps/EdgeExec/Install-Edge.cmd", "Install-Edge.cmd"))
BRIDGE_KEYS = ("symbol_map", "heartbeat_s", "backfill_days", "gap_min_minutes", "live_max_delay_s", "future_tol_s",
               "clock_skew_warn_s", "max_body_kb", "max_bars", "jump_pct")
EDGE_KEYS = ("bind", "mt4_port", "status_port", "retention_days", "status_every_s", "periodic_every_s",
             "disk_warn_mib", "controller_warn_s", "shadow", "packages", "gateway")
# 影子行情組裝要的 settings.shadow 鍵（工作站上沒有 settings.yaml；經覆寫檔的 shadow 段帶過去）
SHADOW_KEYS = ("closures", "incremental_bars", "incremental_bars_audit_every")
CONTROL = {"status": "status", "hold": "hold", "release": "release"}      # 子命令 → fx edge 子命令（固定）
_REL_RE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]{0,100}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")


class DeployError(Exception):
    pass


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _rel(value: str) -> str:
    if not _REL_RE.fullmatch(value) or ".." in value.split("/"):
        raise DeployError(f"不合法的遠端相對路徑：{value!r}")
    return value


# ── 組成部分 ────────────────────────────────────────────
def edge_root_abs(host) -> str:
    if not host.remote_home:
        raise DeployError(f"{host.id} 沒有設定 remote_home，無法決定工作站絕對路徑")
    return f"{host.remote_home.replace(chr(92), '/').rstrip('/')}/{host.remote_root}/{EDGE_DIR}"


def build_override(host, st: dict) -> dict:
    """生成 config/edge.local.yaml 的內容（映射）。不含令牌，只含令牌檔路徑。"""
    # Windows OpenSSH 的使用者目錄可能帶機器名，未固定時讓執行器從專案根解析。
    root_abs = edge_root_abs(host) if host.remote_home else EDGE_DIR
    token_path = f"{root_abs}/secret/bridge.token"
    e = {k: (st.get("edge") or {})[k] for k in EDGE_KEYS if (st.get("edge") or {}).get(k) is not None}
    e.update({"root": root_abs, "bind": "127.0.0.1", "token_file": token_path,
              "workstation": host.id})          # E3：策略包的 workstation 必須等於它
    if host.id == "windows-mt4":
        # 家用僅收行情。不能繼承其他工作站的交易權、策略包或影子開關。
        e.update(shadow={"enabled": False}, packages={"enabled": False},
                 gateway={"enabled": False, "send_enabled": False})
    b = {k: (st.get("bridge") or {})[k] for k in BRIDGE_KEYS if (st.get("bridge") or {}).get(k) is not None}
    b.update({"allow_ips": ["127.0.0.1"], "history_check": False, "token_file": token_path})
    sh = {k: (st.get("shadow") or {})[k] for k in SHADOW_KEYS if k in (st.get("shadow") or {})}
    return {"edge": e, "bridge": b, "shadow": sh}


def override_text(host, st: dict) -> str:
    head = "# 由 scripts/deploy_edge.py 生成；工作站執行器本機覆寫檔（不含令牌）。\n"
    return head + yaml.safe_dump(build_override(host, st), sort_keys=False, allow_unicode=True)


def static_files() -> list[tuple[Path, str]]:
    out = [(ROOT / a, _rel(b)) for a, b in STATIC_FILES]
    out += [(ROOT / a, _rel(b)) for a, b in OPTIONAL_FILES if (ROOT / a).is_file()]
    # E4 工作站網關按 MT4 當下登入的服務器取券商規則（hedging／FIFO 探測結果）；沒有該服務器的 ⟹ 停新增風險
    out += [(p, _rel(f"config/broker_rules/{p.name}")) for p in sorted((ROOT / "config" / "broker_rules").glob("*.json"))]
    return out


def package_public_key() -> str | None:
    """本機策略包私鑰對應的公鑰 hex（fx package keygen 產生）；還沒有金鑰 ⟹ None。私鑰不離開本機。"""
    from fx.live.package_cmd import PackageCmdError, key_path, public_hex
    try:
        return public_hex(key_path(ROOT))
    except PackageCmdError as e:
        raise DeployError(f"策略包金鑰：{e}") from None


def backend_summary() -> dict:
    try:
        srcs = dwc._backend_sources()
    except Exception as e:  # noqa: BLE001 - plan 只是展示
        return {"error": f"{type(e).__name__}: {e}"}
    h = hashlib.sha256()
    for p in srcs:
        h.update(p.relative_to(ROOT).as_posix().encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    return {"files": len(srcs), "combined_sha256": h.hexdigest()}


def _backend_update(host):
    """重用既有的「只更新後端」路徑：deploy_windows_client.install(host, backend_only=True)。"""
    return dwc.install(host, backend_only=True)


# ── 遠端執行 ────────────────────────────────────────────
def _encoded(script: str) -> str:
    script = "$ProgressPreference='SilentlyContinue'; " + script
    return "powershell -NoProfile -NonInteractive -EncodedCommand " + base64.b64encode(
        script.encode("utf-16-le")).decode("ascii")


def remote_ps(host, script: str, timeout: int = 90, scrub: tuple = (), retry: bool = True) -> subprocess.CompletedProcess:
    """跑固定 PowerShell 模板；ssh 返回 255（連線層失敗）時退避重試。

    retry=True 只許用於冪等模板（唯讀、或重跑結果相同）；本檔每個呼叫點旁都註明了冪等理由。"""
    argv = [*host._base_command(batch=True)[:-1], host.destination, _encoded(script)]
    r = dwc.run_transport(argv, timeout=timeout, retry=retry, scrub=scrub, kind="ssh", label="遠端指令")
    r.stdout, r.stderr = _scrub(r.stdout, scrub), _scrub(r.stderr, scrub)
    return r


def _scrub(text, secrets) -> str:
    text = text or ""
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def upload(host, local: Path, rel: str, scrub: tuple = ()) -> None:
    """scp 上傳；覆寫同一路徑 ⟹ 冪等，連線層失敗可重試。令牌經檔案傳輸，不在 argv／日誌。"""
    rel = f"{host.remote_root}/{_rel(rel)}"
    r = dwc.run_transport(host.upload_command(local, rel), timeout=180, retry=True, scrub=scrub,
                          kind="scp", label=f"上傳 {rel}")
    if r.returncode != 0:
        raise DeployError(f"上傳 {rel} 失敗：{_scrub((r.stderr or '').strip(), scrub)[:300]}")


def _need_ok(r, what: str):
    if r.returncode != 0:
        raise DeployError(f"{what} 失敗（返回碼 {r.returncode}）：{((r.stderr or '') + (r.stdout or '')).strip()[:500]}")
    return r


def remote_hashes(host, rels: list[str], scrub: tuple = ()) -> dict:
    """唯讀（只算雜湊）⟹ 可重試。"""
    items = ",".join(f"'{_rel(r)}'" for r in rels)
    script = (f"$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; $o=[ordered]@{{}}; "
              f"foreach($p in @({items})){{ $f=Join-Path $root $p; "
              f"if(Test-Path -LiteralPath $f -PathType Leaf){{ $o[$p]=(Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash.ToLowerInvariant() }} "
              f"else {{ $o[$p]=$null }} }}; $o | ConvertTo-Json -Compress")
    r = _need_ok(remote_ps(host, script, scrub=scrub), "遠端核對 sha256")
    return json.loads(r.stdout.strip().splitlines()[-1])


def run_edge_control(host, action: str) -> subprocess.CompletedProcess:
    """status 唯讀；hold／release 是建立／刪除 run/hold 標記（fx edge 文件標明冪等）⟹ 皆可重試。"""
    sub = CONTROL[action]          # KeyError ⟹ 不在白名單
    script = (f"$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; Set-Location -LiteralPath $root; "
              f"& (Join-Path $root 'runtime\\python.exe') -B -m fx.edge {sub}; exit $LASTEXITCODE")
    return remote_ps(host, script, timeout=60)


# ── 子命令 ──────────────────────────────────────────────
def cmd_plan(host, st, out=print) -> int:
    out(f"目標：{host.id}（{host.destination}），遠端根 {host.remote_home or '%USERPROFILE%'}/{host.remote_root}（不連線，只列計劃）")
    bs = backend_summary()
    out(f"① 後端程式碼：重用 deploy_windows_client.install(backend_only=True)；{json.dumps(bs, ensure_ascii=False)}")
    text = override_text(host, st)
    out(f"② 生成 {OVERRIDE_REL}  sha256={sha256_bytes(text.encode('utf-8'))}")
    for line in text.splitlines():
        out(f"     | {line}")
    try:
        tok = load_token(st.get("bridge") or {}, ROOT)
        out(f"③ 令牌 → {TOKEN_REL}：{'本機可取得（不顯示）' if tok else '本機取不到令牌！push 會中止'}")
    except ConfigError as e:
        out(f"③ 令牌 → {TOKEN_REL}：本機取不到（{e}）")
    try:
        pub = None if host.id == "windows-mt4" else package_public_key()
        out("③b 家用只收行情，略過策略包公鑰" if host.id == "windows-mt4" else
            f"③b 策略包公鑰 → {PACKAGE_PUB_REL}：" + (f"{pub[:16]}…" if pub else "本機尚無金鑰（fx package keygen），略過"))
    except Exception as e:  # noqa: BLE001 - plan 只是展示
        out(f"③b 策略包公鑰 → {PACKAGE_PUB_REL}：讀不到（{e}）")
    out("④⑤ 上傳檔案：")
    for local, rel in _files_for(host):
        out(f"     {rel}  <- {local.relative_to(ROOT)}  sha256={sha256_bytes(local.read_bytes())}")
    for a, b in OPTIONAL_FILES:
        if not (ROOT / a).is_file():
            out(f"     {b}  （本機尚無 {a}，略過）")
    out(f"⑤ 遠端編譯 build.ps1 → {EXEC_OUT}（先編到 FxExec.new.exe，成功才換上；面板執行中換檔失敗只警告，新版待下次關閉面板時換上）")
    return 0


# 面板與看門狗跑在桌面帳戶（UAC 受限權杖下 Administrators 組不生效）⟹ 令牌目錄要單獨給它唯讀（12-13 實戰）
DESKTOP_USER = "Administrator"


def _desktop_user(host):
    return "Administer" if host.id == "windows-mt4" else DESKTOP_USER


def _files_for(host):
    if host.id == "windows-mt4":
        yield ROOT / "apps/WindowsWorker/FxWorker.cs", "ResearchClient.cs"
    for local, rel in static_files():
        if host.id != "windows-mt4" or rel != "config/live_routing.yaml":
            yield local, rel


def cmd_push(host, st, *, skip_backend=False, out=print) -> int:
    try:
        tok = load_token(st.get("bridge") or {}, ROOT)
    except ConfigError as e:
        out(f"[失敗] 令牌來源：{e}")
        return 1
    if not tok:
        out("[失敗] 本機沒有 bridge 令牌（FX_BRIDGE_TOKEN / bridge.token_file / .env），中止")
        return 1
    scrub = (tok,)
    try:
        if skip_backend:
            out("[略過] ① 後端程式碼（--skip-backend）")
        else:
            res = _backend_update(host)
            out(f"[成功] ① 後端程式碼已更新：{json.dumps({k: v for k, v in (res or {}).items() if k in ('backend_updated', 'sha256')}, ensure_ascii=False)}")
        mk = ";".join(f"New-Item -ItemType Directory -Force -Path (Join-Path $root '{_rel(d)}') | Out-Null" for d in REMOTE_DIRS)
        desktop = _desktop_user(host)
        acl = ("$id=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value; "
               "$d=Join-Path $root '.edge\\secret'; "
               "icacls.exe $d /inheritance:r /grant:r ('*'+$id+':(OI)(CI)F') '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' ('" + desktop + ":(OI)(CI)R') | Out-Null; "
               "if($LASTEXITCODE -ne 0){ throw 'icacls failed' }")
        # 冪等：New-Item -Force 與 icacls 重跑結果相同 ⟹ 可重試
        _need_ok(remote_ps(host, f"$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; {mk}; {acl}"),
                 "建立遠端目錄與令牌目錄權限")
        out("[成功] 建立遠端目錄（config、.edge/run、.edge/secret，secret 限本人／SYSTEM／Administrators／桌面帳戶唯讀）")

        expect: dict[str, str] = {}
        with tempfile.TemporaryDirectory(prefix="fx-edge-deploy-") as tmp:
            yml = Path(tmp) / "edge.local.yaml"
            text = override_text(host, st)
            assert tok not in text
            yml.write_text(text, encoding="utf-8")
            upload(host, yml, OVERRIDE_REL, scrub)
            expect[OVERRIDE_REL] = sha256_bytes(text.encode("utf-8"))
            out(f"[成功] ② 上傳 {OVERRIDE_REL}")
            tf = Path(tmp) / "bridge.token"
            tf.write_text(tok, encoding="utf-8")
            tf.chmod(0o600)
            upload(host, tf, TOKEN_REL, scrub)
            expect[TOKEN_REL] = sha256_bytes(tok.encode("utf-8"))
            tf.unlink()
            out("[成功] ③ 上傳令牌檔（內容不顯示）")
            pub = None if host.id == "windows-mt4" else package_public_key()
            if pub:
                pf = Path(tmp) / "package_ed25519.pub"
                pf.write_bytes(pub.encode("ascii") + b"\n")
                upload(host, pf, PACKAGE_PUB_REL, scrub)
                expect[PACKAGE_PUB_REL] = sha256_bytes(pf.read_bytes())
                out("[成功] ③b 上傳策略包公鑰")
            else:
                out("[略過] ③b 未部署策略包公鑰")
        for local, rel in _files_for(host):
            upload(host, local, rel, scrub)
            expect[rel] = sha256_bytes(local.read_bytes())
            out(f"[成功] ④⑤ 上傳 {rel}")
        got = remote_hashes(host, list(expect), scrub)
        bad = [k for k, v in expect.items() if got.get(k) != v]
        if bad:
            raise DeployError(f"遠端 sha256 不符：{', '.join(bad)}")
        out(f"[成功] 遠端 sha256 核對一致（{len(expect)} 個檔案）")
        # 冪等：先刪 FxExec.new.exe 再編、編到 .new 成功才換上；重跑結果相同 ⟹ 可重試。
        # 面板執行中時 FxExec.exe 被鎖、換上會失敗：這是已知情況，回報 FXEXEC_IN_USE 而不是整個 push 失敗。
        research = " -ResearchSource (Join-Path $root 'ResearchClient.cs')" if host.id == "windows-mt4" else ""
        build = ("$ErrorActionPreference='Stop'; $root=" + host.powershell_worker_root + "; "
                 f"$new=Join-Path $root 'FxExec.new.exe'; $dst=Join-Path $root '{EXEC_OUT}'; "
                 "if(Test-Path -LiteralPath $new){ Remove-Item -LiteralPath $new -Force }; "
                 f"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (Join-Path $root 'build.ps1') -OutputPath $new{research}; "
                 "if($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath $new -PathType Leaf)){ throw 'FxExec build failed' }; "
                 "try { Move-Item -LiteralPath $new -Destination $dst -Force -ErrorAction Stop } "
                 "catch [System.IO.IOException],[System.UnauthorizedAccessException] { "
                 "'" + IN_USE_MARK + "'; exit 0 }; "
                 "(Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash.ToLowerInvariant()")
        r = _need_ok(remote_ps(host, build, timeout=180, scrub=scrub), "遠端編譯 FxExec")
        digest = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
        if digest == IN_USE_MARK:
            out(f"[警告] ⑤ FxExec 面板執行中，新版待下次關閉面板時換上（新版已編成 FxExec.new.exe，{EXEC_OUT} 仍是舊版；不算 push 失敗）")
        elif not _SHA_RE.fullmatch(digest):
            raise DeployError("遠端編譯沒有回報 FxExec.exe 的 sha256")
        else:
            out(f"[成功] ⑤ 編譯 {EXEC_OUT}  sha256={digest}")
        smoke = ("$ErrorActionPreference='Stop'; $root=" + host.powershell_worker_root + "; Set-Location -LiteralPath $root; "
                 "& (Join-Path $root 'runtime\\python.exe') -B -m fx.edge --help | Out-Null; if ($LASTEXITCODE -eq 0) { 'edge-entry-ok' }; exit $LASTEXITCODE")
        # 唯讀 ⟹ 可重試
        r = _need_ok(remote_ps(host, smoke, scrub=scrub), "遠端 import fx.edge 冒煙")
        out(f"[成功] 冒煙：{r.stdout.strip()}")
    except (DeployError, subprocess.SubprocessError, OSError, RuntimeError) as e:
        out(f"[失敗] {_scrub(str(e), scrub)}")
        return 1
    out("push 完成（未啟動執行器；啟動由 FxExec／安裝腳本負責）。")
    return 0


def cmd_control(host, action: str, out=print) -> int:
    try:
        r = run_edge_control(host, action)
    except (subprocess.SubprocessError, OSError, RuntimeError) as e:
        out(f"[失敗] 遠端 {action}：{e}")
        return 1
    if r.stdout.strip():
        out(r.stdout.rstrip())
    if r.returncode != 0:
        out(f"[失敗] 遠端 fx edge {action} 返回碼 {r.returncode}：{(r.stderr or '').strip()[:500]}")
    return r.returncode


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", required=True, help="shadow.workers 的主機代號（如 windows-office）")
    ap.add_argument("action", choices=["plan", "push", *CONTROL])
    ap.add_argument("--skip-backend", action="store_true", help="push 時略過 ① 後端程式碼更新")
    args = ap.parse_args(argv)
    st = config.settings()
    host = load_hosts(st).get(args.host)
    if host is None or not host.enabled:
        ap.error(f"工作站 {args.host} 未啟用或未登記")
    if args.action == "plan":
        return cmd_plan(host, st)
    if args.action == "push":
        return cmd_push(host, st, skip_backend=args.skip_backend)
    return cmd_control(host, args.action)


if __name__ == "__main__":
    sys.exit(main())
