"""Reserve workstation compute slots across console schedulers.

Kept for existing imports: the slots are now the compute ledger (``fx.compute_pool``), which also
checks each station's memory budget against the shadow pipelines running there.
"""
from ..compute_pool import ComputePool as WorkerSlots

__all__ = ["WorkerSlots"]
