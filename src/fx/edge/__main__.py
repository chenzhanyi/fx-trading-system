"""工作站獨立入口：python -m fx.edge <子命令>。

不經 fx 總入口（fx.cli 會載入影子等模組，其中用到 Windows 沒有的 fcntl）。子命令與 `fx edge …` 相同。
"""
import argparse
import sys

from .cli import add_args


def main(argv=None):
    p = argparse.ArgumentParser(prog="fx.edge", description="工作站自治執行器")
    add_args(p)
    args = p.parse_args(argv)
    if not hasattr(args, "func"):
        p.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    rc = main()
    sys.exit(rc if isinstance(rc, int) else 0)
