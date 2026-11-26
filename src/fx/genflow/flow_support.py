"""Shared flow errors and file size limits used by the facade and operation mixins."""

COPY_MAX = 1_000_000


class FlowError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message
