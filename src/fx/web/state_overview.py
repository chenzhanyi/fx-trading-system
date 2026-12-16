"""Read-only workstation status for the system page."""
from ..diag.state_overview import SECTION_LABELS, configured_overview, details


def overview(server):
    result = configured_overview(server.app.data_dir)
    for host in result["workstations"]:
        host["sections"] = [
            {"label": label, "status": host[key]["status"], "reason": host[key]["reason"],
             "details": details(key, host[key])}
            for key, label in SECTION_LABELS.items() if key in host
        ]
    return result
