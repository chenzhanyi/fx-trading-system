"""Reserve workstation compute slots across console schedulers."""
from threading import Lock


class WorkerSlots:
    def __init__(self):
        self._lock = Lock()
        self._owners: dict[str, str] = {}

    def acquire(self, worker: str, owner: str) -> bool:
        with self._lock:
            if worker in self._owners:
                return False
            self._owners[worker] = owner
            return True

    def release(self, worker: str, owner: str):
        with self._lock:
            if self._owners.get(worker) == owner:
                del self._owners[worker]

    def owners(self) -> dict[str, str]:
        with self._lock:
            return self._owners.copy()
