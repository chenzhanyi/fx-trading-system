"""Bounded JSONL client for an assigned shadow worker."""
from __future__ import annotations

import json
import subprocess
import threading


class RemoteError(RuntimeError):
    pass


class RemoteWorker:
    def __init__(self, host, *, timeout=8.0, init_timeout=60.0):
        self.host = host
        self.timeout = timeout
        # init replays the whole history on the worker; a CPU-capped station needs far longer than a
        # per-minute advance (office: ~16 s for ~4,100 M1 bars at 5% CPU, and it grows with history).
        self.init_timeout = init_timeout
        self.process = None
        self.ready = False

    def _request(self, payload, timeout=None):
        if self.process is None or self.process.poll() is not None:
            self.close()
            try:
                self.process = subprocess.Popen(self.host.worker_command(), stdin=subprocess.PIPE,
                                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                                text=True, bufsize=1)
            except Exception as exc:
                raise RemoteError(f"worker_start: {exc}") from exc
        process = self.process
        result = []
        failure = []

        def exchange():
            try:
                process.stdin.write(json.dumps(payload, ensure_ascii=False, allow_nan=False,
                                               separators=(",", ":")) + "\n")
                process.stdin.flush()
                line = process.stdout.readline()
                if not line:
                    raise RemoteError("worker_closed_stdout")
                response = json.loads(line)
                if not isinstance(response, dict) or not response.get("ok"):
                    raise RemoteError((response or {}).get("error", "invalid_worker_response"))
                result.append(response)
            except Exception as exc:
                failure.append(exc)

        thread = threading.Thread(target=exchange, daemon=True)
        thread.start()
        thread.join(self.timeout if timeout is None else timeout)
        if thread.is_alive():
            self.close()
            raise RemoteError("worker_timeout")
        if failure:
            self.close()
            exc = failure[0]
            if isinstance(exc, RemoteError):
                raise exc
            raise RemoteError(f"worker_io: {exc}") from exc
        return result[0]

    def initialize(self, config, strategy, market):
        ping = self._request({"op": "ping"})
        digest = ping.get("deps_sha256")
        compatible = digest == config.get("deps_sha256")
        if not compatible and ping.get("protocol") == 1:
            from ..stratgen.freeze import deps_sha256
            from .execution import legacy_costs_digest_compatible
            current = deps_sha256()
            compatible = digest == current["combined"] and legacy_costs_digest_compatible(config, current)
        if ping.get("protocol") != 1 or not compatible:
            raise RemoteError("worker_incompatible")
        response = self._request({"op": "init", "name": config["id"], "config": config,
                                  "strategy": strategy, "market": market}, timeout=self.init_timeout)
        self.ready = True
        return response

    def advance(self, name, market):
        if not self.ready:
            raise RemoteError("worker_not_initialized")
        return self._request({"op": "advance", "name": name, "market": market})

    def close(self):
        self.ready = False
        process, self.process = self.process, None
        if process is not None:
            try:
                process.kill()
            except Exception:
                pass
            try:
                process.wait(timeout=0.5)
            except Exception:
                pass
            for stream in (process.stdin, process.stdout):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
