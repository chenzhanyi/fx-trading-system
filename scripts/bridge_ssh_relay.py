#!/usr/bin/env python3
"""家用行情管理入口。保留原服務識別碼，兩種模式只啟動其一。"""
from __future__ import annotations

import sys

from fx.data import config
from fx.edge.home import market_only


def main(argv):
    if argv != ["windows-mt4"]:
        raise SystemExit("只支援已登記的家用工作站")
    settings = config.settings()
    hosts = ((settings.get("edge") or {}).get("pull") or {}).get("hosts") or {}
    if "windows-mt4" in hosts:
        if not market_only(settings):
            raise SystemExit("家用回傳必須明確設定為只收行情")
        from fx.edge.pull import main as pull
        return pull("windows-mt4")
    from fx.bridge.sshrelay import main as relay
    return relay(argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
