"""Shared flow errors and file size limits used by the facade and operation mixins."""

def facade_global(name):
    """Resolve a name as the original ``flow`` module did at call time.

    Keeping this lookup dynamic preserves integrations and tests that patch the
    compatibility facade, without temporarily mutating module globals (which
    would race when flow operations run concurrently).
    """
    from . import flow

    return getattr(flow, name)


COPY_MAX = 1_000_000


class FlowError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message
