"""JSON CLI shared by the Windows workstation client and controller."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from . import (begin_use, cache_put, configure, end_use, heartbeat, refresh_usage, remove_lease, runtime_root,
               set_accepting, status, sweep_leases)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _boolean(value):
    if value not in ("true", "false"):
        raise argparse.ArgumentTypeError("expected true or false")
    return value == "true"


def _parse():
    parser = Parser()
    parser.add_argument("--root", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status").set_defaults(action=status, arguments=())
    commands.add_parser("heartbeat").set_defaults(action=heartbeat, arguments=())
    # Started detached by `status` when the cached cache-usage figures are missing or old.
    commands.add_parser("refresh-usage").set_defaults(action=refresh_usage, arguments=())
    settings = commands.add_parser("configure")
    settings.add_argument("--data-dir", required=True)
    settings.add_argument("--cpu-percent", type=int, required=True)
    settings.add_argument("--memory-mib", type=int, required=True)
    settings.add_argument("--limits-enabled", type=_boolean)
    settings.set_defaults(action=configure, arguments=("data_dir", "cpu_percent", "memory_mib", "limits_enabled"))
    accepting = commands.add_parser("set-accepting")
    accepting.add_argument("accepting", type=_boolean)
    accepting.set_defaults(action=set_accepting, arguments=("accepting",))
    begin = commands.add_parser("begin-use")
    begin.add_argument("task_id")
    begin.add_argument("kind")
    begin.set_defaults(action=begin_use, arguments=("task_id", "kind"))
    end = commands.add_parser("end-use")
    end.add_argument("task_id")
    end.set_defaults(action=end_use, arguments=("task_id",))
    # Lists every lease with a live/stale/unknown verdict and removes only stale ones.
    commands.add_parser("sweep-leases").set_defaults(action=sweep_leases, arguments=())
    # Operator only: removes one lease the sweep will not (e.g. "unknown" for a damaged pid file).
    remove = commands.add_parser("remove-lease")
    remove.add_argument("task_id")
    remove.add_argument("--force", action="store_true")
    remove.set_defaults(action=remove_lease, arguments=("task_id", "force"))
    put = commands.add_parser("cache-put")
    put.add_argument("task_id")
    put.add_argument("digest")
    put.set_defaults(action=cache_put, arguments=("task_id", "digest"))
    return parser.parse_args()


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    try:
        args = _parse()
        root = args.root.resolve() if args.root else runtime_root()
        result = {"ok": True, **args.action(root, *(getattr(args, name) for name in args.arguments))}
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc) or type(exc).__name__}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
