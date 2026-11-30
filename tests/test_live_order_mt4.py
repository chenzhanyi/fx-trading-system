"""無介面下單 MT4 的部署／會話（不連線）：遠端呼叫不靠 stdin、腳本與資料走上傳檔、租約 + 看門狗、停止、不殘留。

FakeWindows 模擬 windows-mt4 上 mt4ssh 的行為：scp 上傳檔、cmd 建目錄、powershell -File 跑腳本（按腳本名模擬語義），
SSH 斷線不殺遠端程序（實測事實），看門狗按租約檔逾時結束 terminal。
"""
import json
import re
import subprocess
import threading
from pathlib import Path

import pytest

from fx.cli import main as fx_main
from fx.data import config
from fx.live import order_mt4 as om
from fx.shadow.hosts import _REMOTE_TOKEN_RE, load_hosts


@pytest.fixture
def cfg():
    return om.load_config(config.settings())


@pytest.fixture
def host(cfg):
    return load_hosts(config.settings())[cfg.host]


class FakeWindows:
    """遠端：檔案、程序表、租約檔。呼叫介面與 Remote.run 相同：(argv, timeout) -> (rc, 輸出)。"""

    def __init__(self):
        self.t = 1_000_000.0
        self.files: dict[str, bytes] = {}
        self.procs: dict[int, str] = {}            # pid -> terminal / watchdog
        self.pidfile: dict[str, int] = {}
        self.lease = None
        self.lease_s = None
        self.next_pid = 5000
        self.fail = set()                          # 讓哪些腳本的 SSH 失敗
        self.calls = []
        self.data_seen = []
        self.acl: dict[str, str] = {}              # 檔案 -> empty（scp 依 0600 給的空 DACL）/ inherited
        self.tmp_acl_reset = False

    def _spawn(self, kind):
        self.next_pid += 1
        self.procs[self.next_pid] = kind
        return self.next_pid

    def _stop_all(self):
        killed = sorted(self.procs)
        self.procs.clear()
        self.pidfile.clear()
        self.lease = None
        return killed

    def tick(self, seconds):
        """時間前進；看門狗按租約逾時結束 terminal 並自我結束。"""
        self.t += seconds
        wd = self.pidfile.get("watchdog")
        if wd in self.procs and self.lease_s is not None:
            if self.lease is None or self.t - self.lease > self.lease_s:
                self._stop_all()
            elif self.pidfile.get("terminal") not in self.procs:
                self.procs.pop(wd, None)
                self.pidfile.pop("watchdog", None)

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if Path(argv[0]).name == "scp":
            local, dest = argv[-2], argv[-1]
            key = dest.split(":", 1)[1]
            assert Path(local).stat().st_mode & 0o777 == 0o600
            self.files[key] = Path(local).read_bytes()
            self.acl[key] = "empty"                # Windows OpenSSH：0600 ⟹ 空 DACL，誰都讀不了
            return 0, ""
        remote = argv[-1]
        if remote.startswith("if not exist"):
            return 0, ""
        if remote.startswith("icacls "):
            target = remote.split()[1].replace("\\", "/")
            if "/T" in remote.split() or target == om.REMOTE_TMP:
                self.tmp_acl_reset = True          # 不許對目錄 /reset /T（會還原 tmp 的收緊權限）
            if target not in self.files:
                return 2, "The system cannot find the file specified."
            self.acl[target] = "inherited"
            return 0, "Successfully processed 1 files"
        m = re.match(r"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (\S+)(.*)", remote)
        assert m, remote
        name = m.group(1).rsplit("\\", 1)[-1]
        args = m.group(2).split()
        script_key = next(k for k in self.files if k.endswith("/" + name))
        assert self.files[script_key].startswith(b"\xef\xbb\xbf")          # 腳本帶 BOM
        if self.acl.get(script_key) != "inherited":
            return 1, f"Access to the path '{name}' is denied."
        if name in self.fail:
            return 255, "ssh: connect to host: Operation timed out"
        if name == "lockdir.ps1":
            for k in [k for k in self.files if "/data-" in k]:
                del self.files[k]
            return 0, "FXLOCK ok"
        if name in ("deploy.ps1", "credential.ps1"):
            key = next(k for k in self.files if k.endswith("/" + args[0].rsplit("\\", 1)[-1]))
            if self.acl.get(key) != "inherited":
                return 1, "Access to the data file is denied."
            data = json.loads(self.files.pop(key))                         # 讀完即刪
            self.data_seen.append(data)
            if name == "credential.ps1":
                return 0, "FXCRED done"
            return 0, "FXDEPLOY DRYRUN-OK" if data["dry_run"] else "FXDEPLOY COMPILE-OK"
        kv = dict(zip(args[0::2], args[1::2]))
        if name == "start.ps1":
            self._stop_all()
            self.lease_s = int(kv["-LeaseS"])
            self.lease = self.t
            tp, wp = self._spawn("terminal"), self._spawn("watchdog")
            self.pidfile.update(terminal=tp, watchdog=wp)
            return 0, f"FXSTART terminal={tp} watchdog={wp} session=0"
        if name == "keepalive.ps1":
            tp, wp = self.pidfile.get("terminal", 0), self.pidfile.get("watchdog", 0)
            ta, wa = tp in self.procs, wp in self.procs
            if ta and wa:
                self.lease = self.t
            return 0, "FXKEEP " + json.dumps({"terminal_pid": tp, "terminal_alive": ta, "watchdog_pid": wp,
                                              "watchdog_alive": wa, "renewed": ta and wa})
        if name == "stop.ps1":
            return 0, "FXSTOP stop " + ",".join(map(str, self._stop_all()))
        raise AssertionError(name)


def _session(cfg, host, fake, *, stop_after=None, on_wait=None):
    statuses = []
    sess = om.Session(cfg, om.Remote(host, run=fake), now=lambda: fake.t,
                      write_status=lambda s: statuses.append(dict(s)))
    n = {"waits": 0}

    def wait(seconds):
        n["waits"] += 1
        fake.tick(seconds)
        if on_wait:
            on_wait(n["waits"])
        if stop_after is not None and n["waits"] >= stop_after:
            sess.stop()
        return sess.stop_event.is_set()
    sess.wait = wait
    return sess, statuses


# ── 設定 ───────────────────────────────────────────
def test_config_is_demo02_and_validated(cfg):
    assert cfg.login == 52147990 and cfg.server == "FXCM-USDDemo02"
    assert cfg.install_dir == r"C:\Program Files (x86)\FXCM MetaTrader 4"
    assert (cfg.keepalive_s, cfg.lease_timeout_s) == (10, 45)
    with pytest.raises(om.OrderMt4Error):
        om.load_config({"live_gateway": {"order_mt4": {**cfg.__dict__, "portable_subdir": "..\\evil"}}})
    with pytest.raises(om.OrderMt4Error):
        om.load_config({"live_gateway": {"order_mt4": {**cfg.__dict__, "install_dir": "C:\\x;calc"}}})
    with pytest.raises(om.OrderMt4Error):
        om.load_config({"live_gateway": {"order_mt4": {**cfg.__dict__, "lease_timeout_s": 15}}})


def test_routing_allowlist_matches_order_mt4(cfg):
    from fx.live import routing
    r = routing.load(config.settings())
    assert (r.account.server, r.account.login) == (cfg.server, cfg.login)
    assert r.send_enabled is False


# ── 遠端呼叫：不靠 stdin、腳本走 -File、資料走上傳檔 ─────────
def test_every_remote_call_uses_devnull_stdin(host, monkeypatch, tmp_path):
    seen = []

    def fake_run(argv, **kw):
        seen.append(kw)
        assert kw.get("stdin") is subprocess.DEVNULL and "input" not in kw     # stdin 不可用
        return subprocess.CompletedProcess(argv, 0, b"FXLOCK ok", b"")
    monkeypatch.setattr(om.subprocess, "run", fake_run)
    r = om.Remote(host)
    r.mkdir()
    r.upload_text("lockdir.ps1", om.LOCKDIR_PS)
    r.ps("lockdir.ps1")
    r.run_with_data("deploy.ps1", {"x": 1})
    assert len(seen) == 7                      # 建目錄、上傳+重設權限、執行、上傳資料+重設權限+執行


def test_remote_argv_is_whitelisted_short_and_file_based(host, cfg):
    fake = FakeWindows()
    r = om.Remote(host, run=fake)
    r.install(om.SESSION_SCRIPTS)
    r.ps("start.ps1", "-Subdir", cfg.portable_subdir, "-LeaseS", "45")
    for argv in fake.calls:
        if Path(argv[0]).name == "scp":
            assert argv[-1].split(":", 1)[1].startswith(om.REMOTE_TMP + "/")     # 相對家目錄的 .fx-shadow-worker/…
            continue
        remote = argv[-1]
        assert len(remote) < 8000 and "EncodedCommand" not in remote
        assert all(_REMOTE_TOKEN_RE.fullmatch(tok) for tok in remote.split(" "))
        assert "BatchMode=yes" in argv
    assert any(a[-1].startswith("powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
                                ".fx-shadow-worker\\order-mt4\\tmp\\start.ps1") for a in fake.calls)


def test_no_script_reads_stdin():
    for name, text in om.SCRIPTS.items():
        assert "[Console]::In" not in text and "OpenStandardInput" not in text, name
        assert not re.search(r"\$input\b", text), name
    src = (config.ROOT / "src" / "fx" / "live" / "order_mt4.py").read_text(encoding="utf-8")
    assert "stdin=subprocess.PIPE" not in src and "EncodedCommand" not in src.split('"""', 2)[2]


def test_data_file_is_private_deleted_locally_and_remotely(host, monkeypatch):
    fake = FakeWindows()
    local_paths = []
    orig = fake.__call__

    def spy(argv, timeout):
        if Path(argv[0]).name == "scp":
            p = Path(argv[-2])
            local_paths.append(p)
            assert p.stat().st_mode & 0o077 == 0 and p.parent.stat().st_mode & 0o077 == 0
        return orig(argv, timeout)
    r = om.Remote(host, run=spy)
    r.install(("lockdir.ps1", "credential.ps1"))
    rc, out = r.run_with_data("credential.ps1", {"portable_subdir": "fx-order-mt4", "remove": False,
                                                 "password": "s3cret-pw"})
    assert rc == 0 and "FXCRED done" in out
    assert fake.data_seen[0]["password"] == "s3cret-pw"
    assert all(not p.exists() for p in local_paths)                           # Mac 端暫存已刪
    assert not [k for k in fake.files if "/data-" in k]                       # 遠端讀完即刪
    assert not any("s3cret" in " ".join(a) for a in fake.calls)              # 不進命令列
    assert "Remove-Item -LiteralPath $f -Force" in om.PS_HEAD                 # ReadData 讀完即刪
    assert "/inheritance:r" in om.LOCKDIR_PS


# ── 會話：租約、看門狗、停止、不殘留 ─────────────────────
def test_session_keepalive_then_stop_leaves_nothing(cfg, host):
    fake = FakeWindows()
    sess, st = _session(cfg, host, fake, stop_after=6)
    assert sess.run() == 0
    assert sum(c[-1].startswith("powershell") and "keepalive.ps1" in c[-1] for c in fake.calls) == 5
    assert fake.procs == {} and fake.lease is None                             # 主動停止：不殘留
    assert st[-1]["state"] == "stopped" and st[-2]["last_keepalive_ok_at"]


def test_keepalive_lost_longer_than_lease_watchdog_kills_terminal(cfg, host):
    fake = FakeWindows()

    def on_wait(n):
        if n == 2:
            fake.fail.add("keepalive.ps1")                                     # 保活 SSH 斷 60 秒
        if n == 8:
            fake.fail.discard("keepalive.ps1")
    sess, st = _session(cfg, host, fake, on_wait=on_wait)
    assert sess.run() == 1                                                     # 回來時 terminal 已不在 ⟹ 交給 launchd 重拉
    assert fake.procs == {}                                                    # 看門狗結束了 terminal 與自己
    assert any(s["keepalive_failures"] >= 4 for s in st)
    assert any(s["state"] == "remote_down" for s in st)


def test_short_keepalive_gap_within_lease_keeps_terminal(cfg, host):
    fake = FakeWindows()

    def on_wait(n):
        if n == 2:
            fake.fail.add("keepalive.ps1")                                     # 丟兩次（20 秒 < 45 秒）
        if n == 4:
            fake.fail.discard("keepalive.ps1")
    sess, st = _session(cfg, host, fake, stop_after=8, on_wait=on_wait)
    terminal_pids = []
    orig = sess.keepalive

    def spy():
        r = orig()
        terminal_pids.append(sess.state["terminal_pid"])
        return r
    sess.keepalive = spy
    assert sess.run() == 0
    assert len(set(terminal_pids)) == 1                                        # 同一個 terminal 撐過去
    assert fake.procs == {}


def test_stop_when_ssh_down_watchdog_is_the_backstop(cfg, host):
    fake = FakeWindows()
    sess, st = _session(cfg, host, fake, stop_after=2)
    fake.fail.add("stop.ps1")
    assert sess.run() == 0
    assert st[-1]["state"] == "stop_failed" and fake.procs                     # 停止腳本沒跑成
    fake.tick(cfg.lease_timeout_s + 6)                                         # 沒人續租 ⟹ 看門狗兜底
    assert fake.procs == {} and fake.lease is None


def test_restart_clears_stale_terminal_and_watchdog(cfg, host):
    fake = FakeWindows()
    fake.lease_s = 45
    old_t, old_w = fake._spawn("terminal"), fake._spawn("watchdog")           # 上一次會話的殘留
    fake.pidfile.update(terminal=old_t, watchdog=old_w)
    fake.lease = fake.t
    sess, _ = _session(cfg, host, fake, stop_after=1)
    assert sess.start()
    assert old_t not in fake.procs and old_w not in fake.procs
    assert sorted(fake.procs.values()) == ["terminal", "watchdog"]
    sess.shutdown()
    assert fake.procs == {}


def test_start_failure_is_reported_and_cleaned(cfg, host):
    fake = FakeWindows()
    fake.fail.add("start.ps1")
    sess, st = _session(cfg, host, fake)
    assert sess.run() == 1
    assert st[-1]["state"] in ("stopped", "stop_failed") and fake.procs == {}


def test_session_scripts_shape(cfg):
    assert "Start-Process -FilePath $exe" in om.START_PS and "Start-Process -FilePath 'powershell.exe'" in om.START_PS
    assert om.START_PS.index("StopAll 'before-start'") < om.START_PS.index("Start-Process")
    assert "terminal.pid" in om.START_PS and "watchdog.pid" in om.START_PS
    assert "$age -gt $LeaseS" in om.WATCHDOG_PS and "Stop-Process -Id $TerminalPid" in om.WATCHDOG_PS
    assert "(PidOf 'watchdog.pid') -ne $PID" in om.WATCHDOG_PS                 # 被新看門狗取代就退出
    assert "if ($ta -and $wa)" in om.KEEPALIVE_PS                               # 只在兩者都活著時續租
    assert "$_.Path -eq $exe" in om.STOP_BODY                                  # 只動副本路徑的 terminal
    assert "$env:USERPROFILE" in om.START_PS and "mt4ssh" not in om.START_PS
    for name in ("start.ps1", "watchdog.ps1", "keepalive.ps1", "stop.ps1"):
        assert om.SCRIPTS[name].lstrip().startswith("param(")                  # param 必須是第一句


# ── 部署與憑據腳本 ─────────────────────────────────────
def test_start_ini_has_login_server_autotrading_and_no_password(cfg):
    ini = om.start_ini(cfg)
    assert "Login=52147990" in ini and "Server=FXCM-USDDemo02" in ini
    assert "AllowLiveTrading=1" in ini and "Expert=FxOrderEA" in ini and "ExpertParameters=FxOrderEA.set" in ini
    assert "Password" not in ini and ini.endswith("\r\n")


def test_preset_rejects_bad_token_and_payload_shape(cfg):
    with pytest.raises(om.OrderMt4Error):
        om.preset(cfg, "a\nInpLogin=1")
    p = om.deploy_payload(cfg, ea_source=b"//ea", token="t" * 20, dry_run=True)
    assert p["copy_accounts"] and not p["refresh_accounts"] and p["dry_run"]
    assert "InpLogin=52147990" in p["preset"] and "Password" not in json.dumps(p)


def test_deploy_dry_run_through_fake_remote(cfg, host):
    fake = FakeWindows()
    r = om.Remote(host, run=fake)
    r.install(("lockdir.ps1", "deploy.ps1"))
    rc, out = r.run_with_data("deploy.ps1", om.deploy_payload(cfg, ea_source=b"//ea", token="t" * 20, dry_run=True))
    assert rc == 0 and "DRYRUN-OK" in out and not [k for k in fake.files if "/data-" in k]


def test_deploy_script_reads_accounts_dat_only_and_never_writes_source():
    ps = om.DEPLOY_PS
    assert ps.count("$p.source_data_dir") == 1
    assert "Copy-Item -LiteralPath $acc -Destination $dst" in ps
    assert "Get-Content" not in ps.split("accounts.dat")[1].split("# 3.")[0]
    assert "sha8=" in ps and "Substring(0,8)" in ps
    assert "/compile:" in ps and "'/portable'" in ps and "COMPILE-OK" in ps and "DRYRUN-OK" in ps
    assert "-Encoding Default" in ps and "-Encoding Unicode" in ps
    assert "ReadData $args[0]" in ps


def test_redact_hides_password_and_token():
    assert "secret" not in om.redact("Password=secret")
    assert "abc" not in om.redact("InpToken=abc")


def test_credential_and_deploy_scripts_use_upload_not_stdin():
    for name in ("setup_order_mt4_credentials.py", "deploy_order_mt4.py"):
        text = (config.ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "run_with_data(" in text and "input=" not in text and "ps_invocation" not in text
    src = (config.ROOT / "scripts" / "setup_order_mt4_credentials.py").read_text(encoding="utf-8")
    assert "getpass.getpass" in src and "--password" not in src and "print(pw" not in src


def test_deploy_plan_does_not_connect(capsys, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("dep", config.ROOT / "scripts" / "deploy_order_mt4.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    called = []
    monkeypatch.setattr(mod.om.Remote, "install", lambda *a, **k: called.append(1))
    monkeypatch.setattr(mod, "load_token", lambda *a, **k: "t" * 20)
    try:
        rc = mod.main(["--plan"])
    except SystemExit as e:                     # 測試環境沒有令牌
        assert "令牌" in str(e)
        return
    assert rc == 0 and not called
    assert "-File" in capsys.readouterr().out


def test_drill_cli_writes_targets(capsys):
    fx_main(["live", "drill", "emit", "--step", "0", "--price", "1.08"])
    assert "drill-demo-a seq 1" in capsys.readouterr().out


def test_menu_bar_health_needs_ea_book_and_recent_keepalive(tmp_path):
    from datetime import datetime, timedelta, timezone
    from fx.live.routing import gateway_dir
    from fx.operations.manager_snapshot import _enrich_order
    d = gateway_dir(config.settings())
    d.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    (d / "status.json").write_text(json.dumps({"ea": {"last_book_at": now.isoformat(), "age_s": 3,
                                                      "terminal": {"connected": True}}}), encoding="utf-8")

    def health(ok_at, state="running"):
        (d / "mt4order.json").write_text(json.dumps({"state": state, "last_keepalive_ok_at": ok_at,
                                                     "last_error": "保活 SSH 失敗（255）"}), encoding="utf-8")
        row = {"id": "mt4-order-demo"}
        _enrich_order(row)
        return row["error_summary"]
    assert health(now.isoformat(timespec="seconds")) is None
    assert "保活 SSH 已" in health((now - timedelta(seconds=90)).isoformat(timespec="seconds"))
    assert "尚無成功的保活紀錄" in health(None)
    assert "remote_down" in health(now.isoformat(timespec="seconds"), state="remote_down")



def test_uploaded_files_get_acl_reset_before_use(cfg, host):
    fake = FakeWindows()
    r = om.Remote(host, run=fake)
    r.install(("lockdir.ps1", "deploy.ps1"))
    rc, out = r.run_with_data("deploy.ps1", om.deploy_payload(cfg, ea_source=b"//ea", token="t" * 20, dry_run=True))
    assert rc == 0 and "DRYRUN-OK" in out
    seq = [c[-1].split()[0] if Path(c[0]).name != "scp" else "scp" for c in fake.calls]
    for i, kind in enumerate(seq):                                             # 每次上傳緊接重設權限
        if kind == "scp":
            assert seq[i + 1] == "icacls"
    assert not fake.tmp_acl_reset                                              # 沒對 tmp 目錄 /reset /T
    resets = [c[-1] for c in fake.calls if c[-1].startswith("icacls ")]
    assert all(re.fullmatch(r"icacls \.fx-shadow-worker\\order-mt4\\tmp\\[a-z0-9.-]+ /reset /Q", x) for x in resets)


def test_without_acl_reset_the_fake_host_denies_access(cfg, host, monkeypatch):
    """防假綠：拿掉重設這一步，假主機必須像真機一樣拒絕讀取。"""
    fake = FakeWindows()
    monkeypatch.setattr(om.Remote, "reset_acl", lambda self, name, **kw: (0, ""))
    r = om.Remote(host, run=fake)
    with pytest.raises(om.OrderMt4Error, match="denied"):
        r.install(("lockdir.ps1", "deploy.ps1"))


def test_failed_acl_reset_stops_the_flow(cfg, host, monkeypatch):
    fake = FakeWindows()
    r = om.Remote(host, run=fake)
    r.install(("lockdir.ps1", "deploy.ps1"))
    orig = fake.__call__

    def broken(argv, timeout):
        if argv[-1].startswith("icacls "):
            return 5, "Access is denied."
        return orig(argv, timeout)
    r.run = broken
    rc, out = r.run_with_data("deploy.ps1", {"dry_run": True})
    assert rc == 5 and "重設" in out
    assert not any("deploy.ps1 .fx" in c[-1] for c in fake.calls)            # 沒有去執行


def test_gateway_row_shows_order_ea_online_or_offline():
    from datetime import datetime, timedelta, timezone
    from fx.live.routing import gateway_dir
    from fx.operations.manager_snapshot import _enrich_order, _service_detail, order_ea_status
    now = datetime.now(timezone.utc)

    def st(age, **term):
        return {"updated_at": now.isoformat(), "send_enabled": False, "mode": "dry", "strategies": {},
                "ea": {"last_book_at": (now - timedelta(seconds=age)).isoformat(), "login": 52147990,
                       "server": "FXCM-USDDemo02", "trade_mode": "demo",
                       "terminal": {"connected": True, "trade_allowed": True, "guard_ok": True, **term}}}
    on = order_ea_status(st(3), now)
    assert on["online"] and on["text"] == "下單 EA：在線（#52147990 FXCM-USDDemo02）"
    assert order_ea_status(st(95), now)["text"] == "下單 EA：離線 95 秒"
    assert "未允許自動交易" in order_ea_status(st(3, trade_allowed=False), now)["text"]
    assert order_ea_status({}, now)["text"] == "下單 EA：尚未連上"
    d = gateway_dir(config.settings())
    d.mkdir(parents=True, exist_ok=True)
    (d / "status.json").write_text(json.dumps(st(3)), encoding="utf-8")
    row = {"id": "order-gateway", "state": "ready", "detail": "HTTP 就緒"}
    _enrich_order(row)
    assert row["error_summary"] is None and row["order_ea"]["online"]
    assert _service_detail(row) == "網關就緒；下單 EA：在線（#52147990 FXCM-USDDemo02）"
    s2 = st(120)
    s2["send_enabled"] = True
    (d / "status.json").write_text(json.dumps(s2), encoding="utf-8")
    row = {"id": "order-gateway", "state": "ready", "detail": "HTTP 就緒"}
    _enrich_order(row)
    assert "下單 EA：離線 120 秒" in row["error_summary"]               # 總開關開著時離線算問題
