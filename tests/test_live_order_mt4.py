"""無介面下單 MT4 的部署／會話腳本（不連線）：SSH 參數、PowerShell 編碼、啟動設定、憑據規則、CLI。"""
import base64
import json
import re

import pytest

from fx.cli import main as fx_main
from fx.data import config
from fx.live import order_mt4 as om
from fx.shadow.hosts import load_hosts


@pytest.fixture
def cfg():
    return om.load_config(config.settings())


def test_config_is_demo02_and_validated(cfg):
    assert cfg.login == 52147990 and cfg.server == "FXCM-USDDemo02"
    assert cfg.install_dir == r"C:\Program Files (x86)\FXCM MetaTrader 4"          # 不用空的第二套安裝
    bad = {"live_gateway": {"order_mt4": {**cfg.__dict__, "portable_subdir": "..\\evil"}}}
    with pytest.raises(om.OrderMt4Error):
        om.load_config(bad)
    with pytest.raises(om.OrderMt4Error):
        om.load_config({"live_gateway": {"order_mt4": {**cfg.__dict__, "install_dir": "C:\\x;calc"}}})


def test_routing_allowlist_matches_order_mt4(cfg):
    from fx.live import routing
    r = routing.load(config.settings())
    assert (r.account.server, r.account.login) == (cfg.server, cfg.login)
    assert r.send_enabled is False                    # 倉庫裡的總開關預設關


def test_encoded_argv_carries_only_base64_and_fixed_prefix(cfg):
    host = load_hosts(config.settings())[cfg.host]
    argv = om.encoded_ps_argv(host, om.session_ps(cfg), keepalive=True)
    remote = argv[-1]
    assert remote.startswith(om.PS_PREFIX)
    b64 = remote[len(om.PS_PREFIX):]
    assert om.B64_RE.fullmatch(b64)
    assert base64.b64decode(b64).decode("utf-16-le") == om.session_ps(cfg)
    assert "BatchMode=yes" in argv and "ServerAliveCountMax=2" in argv
    assert argv[-2] == host.destination
    with pytest.raises(om.OrderMt4Error):
        om.encoded_ps_argv(host, "x" * 20000)       # 大資料必須走 stdin


def test_start_ini_has_login_server_autotrading_and_no_password(cfg):
    ini = om.start_ini(cfg)
    assert "Login=52147990" in ini and "Server=FXCM-USDDemo02" in ini
    assert "AllowLiveTrading=1" in ini and "Expert=FxOrderEA" in ini and "ExpertParameters=FxOrderEA.set" in ini
    assert "Password" not in ini
    assert ini.endswith("\r\n")


def test_preset_rejects_bad_token_and_payload_shape(cfg):
    with pytest.raises(om.OrderMt4Error):
        om.preset(cfg, "a\nInpLogin=1")
    p = om.deploy_payload(cfg, ea_source=b"//ea", token="t" * 20, dry_run=True)
    assert p["copy_accounts"] and not p["refresh_accounts"] and p["dry_run"]
    assert "InpLogin=52147990" in p["preset"] and "InpServer=FXCM-USDDemo02" in p["preset"]
    assert "Password" not in json.dumps(p)


def test_deploy_script_reads_accounts_dat_only_and_never_writes_source(cfg):
    ps = om.DEPLOY_PS
    # 來源資料目錄只出現在讀取（Join-Path 取 accounts.dat 路徑）一處；所有寫入都在 $root 之下
    assert ps.count("$p.source_data_dir") == 1
    assert "Copy-Item -LiteralPath $acc -Destination $dst" in ps
    for m in re.finditer(r"(WriteAllBytes|WriteAllText|Copy-Item|New-Item|Remove-Item)\(?([^\n]*)", ps):
        assert "$acc" not in m.group(2).split("-Destination")[-1]
    assert "Get-Content" not in ps.split("accounts.dat")[1].split("# 3.")[0]       # 不讀內容
    assert "sha8=" in ps and "Substring(0,8)" in ps
    assert "/compile:" in ps and "'/portable'" in ps and "COMPILE-OK" in ps and "DRYRUN-OK" in ps
    assert "-Encoding Default" in ps and "-Encoding Unicode" in ps                    # 日誌編碼：BOM 判斷


def test_session_script_stops_terminal_on_eof_or_lease_loss(cfg):
    ps = om.session_ps(cfg)
    assert "ReadLineAsync" in ps and "$task.Result -eq $null" in ps
    assert f"TotalSeconds -gt {cfg.lease_timeout_s}" in ps
    assert "Stop-Process -Id $proc.Id" in ps and "'/portable'" in ps
    assert "$env:USERPROFILE" in ps and "mt4ssh" not in ps                          # 不寫死家目錄
    assert "-Encoding Default" in ps


def test_redact_hides_password_and_token():
    assert "secret" not in om.redact("Password=secret")
    assert "abc" not in om.redact("InpToken=abc")


def test_credential_script_takes_password_from_getpass_and_stdin_only():
    src = (config.ROOT / "scripts" / "setup_order_mt4_credentials.py").read_text(encoding="utf-8")
    assert "getpass.getpass" in src and "input=data" in src
    assert "add_argument(\"--password" not in src and "print(pw" not in src
    assert "ReadLine()" in om.CREDENTIAL_PS and "icacls" in om.CREDENTIAL_PS


def test_drill_cli_writes_targets(tmp_path, capsys):
    fx_main(["live", "drill", "emit", "--step", "0", "--price", "1.08"])
    out = capsys.readouterr().out
    assert "drill-demo-a seq 1" in out
