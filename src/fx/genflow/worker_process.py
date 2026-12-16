"""Keep the generation lease until the local provider or verification process exits."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time

_worker = threading.local()


def bind_owner(fd):
    """Called in a queue worker thread, never in the web process."""
    _worker.fd = fd


def launch(argv, **options):
    fd = getattr(_worker, "fd", None)
    if fd is None:
        return subprocess.Popen(argv, start_new_session=True, **options)
    # Only the isolated supervisor inherits the flock. Do not expose it to a
    # provider, a user script or a sandbox. The existing cancel path owns this group.
    command = [sys.executable, "-I", "-S", os.path.abspath(__file__), str(os.getpid()), *argv]
    return subprocess.Popen(command, pass_fds=(fd,), start_new_session=True, **options)


def _supervise(parent, argv):
    if os.getpid() != os.getpgrp() or os.getppid() != parent:
        return 1
    # The original launcher signals this whole session on cancellation. Keep
    # waiting for the child during the grace period, even after receiving TERM.
    signal.signal(signal.SIGTERM, lambda *_: None)
    proc = subprocess.Popen(argv, close_fds=True)
    while True:
        if os.getppid() != parent:
            # Only target our own new process group, never a PID recovered from disk.
            os.killpg(os.getpid(), signal.SIGTERM)
            time.sleep(1)
            os.killpg(os.getpid(), signal.SIGKILL)
        try:
            rc = proc.wait(timeout=0.2)
            return rc if rc >= 0 else 128 - rc
        except subprocess.TimeoutExpired:
            pass


if __name__ == "__main__":
    sys.exit(_supervise(int(sys.argv[1]), sys.argv[2:]))
