"""Compose independent snapshots for the five core console pages."""
from __future__ import annotations

from datetime import datetime, timezone

from .api import ApiError
from .projection_status import admission, panel, timestamp

PAGES = frozenset({"overview", "gen", "screen", "shadow", "system"})


def get_projection(app, page, *, now=None, server=None):
    if page not in PAGES:
        raise ApiError(404, "找不到這個控制台投影")
    observed_at = datetime.now(timezone.utc) if now is None else timestamp(now)
    if observed_at is None:
        raise ValueError("invalid projection clock")
    if page == "shadow":
        from .projection_shadow import shadow
        sources = {"shadow": lambda: shadow(app, observed_at)}
    else:
        from .projection_pages import loaders
        sources = loaders(app, page, observed_at, server=server)
        if page in {"overview", "system"}:
            sources = {"admission": lambda: {"cards": [admission(app, observed_at)]}, **sources}
    return 200, {"page": page, "as_of": observed_at.isoformat(),
                 "panels": {name: panel(name, load, now=observed_at) for name, load in sources.items()}}
