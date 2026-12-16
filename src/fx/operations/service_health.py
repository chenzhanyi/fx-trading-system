"""Aggregate the local manager rows independently of the long-lived console snapshot."""


def service_overall(rows):
    states = {"running" if row.get("state") == "drill_paused" else row.get("state") for row in rows
              if not (row.get("state") == "stopped" and row.get("standby_for"))}
    if states <= {"ready", "running"} and "running" in states:
        return "running"
    if states <= {"ready"}:
        return "ready"
    return "stopped" if states <= {"stopped"} else "degraded"
