"""Shadow worker init gets its own (longer) timeout; per-minute advance keeps the short one."""
import sys
import textwrap

import pytest

from fx.shadow.remote import RemoteError, RemoteWorker

SCRIPT = textwrap.dedent("""
    import json, sys, time
    for line in sys.stdin:
        op = json.loads(line)["op"]
        if op == "ping":
            print(json.dumps({"ok": True, "protocol": 1, "deps_sha256": "x"}), flush=True)
        else:
            time.sleep(0.6)
            print(json.dumps({"ok": True, "op": op}), flush=True)
""")


class Host:
    id = "fake"

    def __init__(self, path):
        self.path = path

    def worker_command(self, mux=False):
        return [sys.executable, str(self.path)]


@pytest.fixture
def host(tmp_path):
    path = tmp_path / "worker.py"
    path.write_text(SCRIPT, encoding="utf-8")
    return Host(path)


def test_slow_init_succeeds_within_init_timeout_but_advance_keeps_short_timeout(host):
    worker = RemoteWorker(host, timeout=0.3, init_timeout=5)
    try:
        assert worker.initialize({"id": "p", "deps_sha256": "x"}, "", [])["op"] == "init"
        with pytest.raises(RemoteError, match="worker_timeout"):
            worker.advance("p", [])
    finally:
        worker.close()


def test_init_still_times_out_when_init_timeout_is_short(host):
    worker = RemoteWorker(host, timeout=0.3, init_timeout=0.3)
    try:
        with pytest.raises(RemoteError, match="worker_timeout"):
            worker.initialize({"id": "p", "deps_sha256": "x"}, "", [])
    finally:
        worker.close()
