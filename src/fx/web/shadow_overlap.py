"""Read-only console adapter for the shadow comparison."""
from pathlib import Path

from ..shadow.overlap import read_report
from ..shadow.readonly import LedgerReadError
from .api import ApiError


def overview(server, query):
    raw = query.get("pipelines", "")
    values = raw if isinstance(raw, list) else [raw]
    names = [name for value in values for name in value.split(",") if name]
    try:
        return read_report(Path(server.app.data_dir) / "shadow", names)
    except LedgerReadError as exc:
        raise ApiError(503, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(400, str(exc)) from exc
