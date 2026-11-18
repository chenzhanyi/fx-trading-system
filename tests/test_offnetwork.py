from datetime import datetime, timezone

from fx.web.offnetwork import evaluate, pipeline_is_offline


NOW = 1_800_000_000.0
STAMP = datetime.fromtimestamp(NOW, timezone.utc).isoformat()


def signals(*, probe_state="offline", probe_error="ssh_failed", checked=STAMP,
            demo_state="offline", age=3600, route="172.20.10.2", network="192.168.1.0/24",
            worker_host="192.168.1.75"):
    return evaluate(home_network=network, worker_host=worker_host,
                    worker_probe={"state": probe_state, "error": probe_error, "last_checked": checked},
                    demo_source={"state": demo_state, "age_s": age,
                                 "last_heartbeat": "2026-11-17T06:45:00+00:00"},
                    default_route=route, now=NOW)


def test_offnetwork_requires_all_three_signals():
    assert signals()["offnetwork"] is True
    assert signals(probe_state="ready", probe_error=None)["offnetwork"] is False
    assert signals(demo_state="online", age=5)["offnetwork"] is False
    assert signals(route="192.168.1.24")["offnetwork"] is False


def test_unknown_for_missing_or_stale_evidence():
    assert signals(network=None)["state"] == "unknown"
    assert signals(route=None)["state"] == "unknown"
    assert signals(checked="2026-11-17T06:45:00+00:00")["state"] == "unknown"
    assert signals(probe_state="checking", probe_error="probe_failed")["offnetwork"] is False


def test_probe_recovery_clears_offnetwork_without_changing_demo_ledger_state():
    result = signals(probe_state="ready", probe_error=None)
    assert result["offnetwork"] is False
    assert result["signals"]["demo_timed_out"] is True


def test_explicit_vpn_host_is_reported_reachable_without_changing_lan_behavior():
    result = evaluate(home_network="192.168.1.0/24", worker_host="100.83.90.53", vpn_host="100.83.90.53",
                      worker_probe={"state": "ready", "last_checked": STAMP},
                      demo_source={"state": "online", "age_s": 5}, default_route="172.20.10.2", now=NOW)
    assert result["worker_connection"] == "vpn"
    assert result["offnetwork"] is False
    assert result["state"] == "not_offnetwork"
    assert signals()["worker_connection"] is None


def test_only_demo_pipeline_gets_offline_annotation():
    visibility = {"offnetwork": True}
    assert pipeline_is_offline({"source": "fxcm-usddemo02"}, visibility)
    assert not pipeline_is_offline({"source": "fxcm-usdreal03"}, visibility)
    assert not pipeline_is_offline({"source": "fxcm-usddemo02", "status": "error"}, {"offnetwork": False})


def test_recent_non_demo_live_bar_keeps_a_merged_pipeline_visible_while_demo_is_offnetwork():
    visibility = {"offnetwork": True, "now": NOW, "feed_fresh_s": 180,
                  "pipeline_status": {"last_bar_source": "fxcm-usdreal03",
                                     "last_bar_backfill": False,
                                     "last_bar_time": datetime.fromtimestamp(NOW - 61, timezone.utc).isoformat()}}
    assert not pipeline_is_offline({"source": "fxcm-usddemo02"}, visibility)

    visibility["pipeline_status"]["last_bar_backfill"] = True
    assert pipeline_is_offline({"source": "fxcm-usddemo02"}, visibility)


def test_non_transport_worker_failure_is_not_called_offline():
    result = signals(probe_state="offline", probe_error="probe_failed")
    assert result["offnetwork"] is False
    assert result["signals"]["demo_timed_out"] is True


def test_stopped_bridge_and_bad_home_network_are_unknown():
    assert signals(demo_state="stopped")["state"] == "unknown"
    assert signals(worker_host="192.168.2.75")["state"] == "unknown"
    assert signals(probe_state="offline", probe_error="PermissionError")["offnetwork"] is False
