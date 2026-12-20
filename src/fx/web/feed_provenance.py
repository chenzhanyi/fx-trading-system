"""Read the sources actually adopted by shadow and the published market, plus workstation evidence."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import pyarrow.parquet as pq
import yaml

from ..bridge.livestore import SOURCE_RE, SYMBOL_RE, source_id
from ..data import config
from ..master.adapters import served_sources
from ..master.policy import apply_live_collection, load_policy
from ..shadow.feed import load_routes
from ..shadow.readonly import LedgerReadError, pipeline_ids
from ..shadow.runner import ID_RE
from ..shadow.source_history import source_history
from .device_links import quote_source_key, simulated_source
from .live_mounts import workstation_of
from .projection_shadow import SHADOW_STALE_SECONDS

MINUTE = timedelta(minutes=1)


def _directory(server, leaf, env, configured):
    # A bound console may point at a completely separate data directory (lab, restored copy).
    value = os.environ.get(env) or configured or "data/" + leaf
    path = Path(value)
    if path.is_absolute():
        return path
    if path.parts[:1] == ("data",):
        return Path(server.app.data_dir).joinpath(*path.parts[1:])
    return config.ROOT / path


def shadow_directory(server):
    settings = getattr(server.console, "settings", None) or {}
    return _directory(server, "shadow", "FX_SHADOW_DIR", (settings.get("shadow") or {}).get("directory"))


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _fresh(when, now, age):
    return when is not None and 0 <= (now - when).total_seconds() <= age


@lru_cache(maxsize=64)
def _day_tail(path, revision):
    """Project only source, kind and time. The builder replaces published day files atomically."""
    with path.open("rb") as stream:
        rows = pq.ParquetFile(stream).read(columns=["time", "kind", "source"]).to_pydict()
    last = first = source = None
    whole_day = True
    for at, kind, selected in zip(reversed(rows["time"]), reversed(rows["kind"]), reversed(rows["source"])):
        if kind != "bar":
            continue
        if last is not None and source != selected:
            whole_day = False
            break
        if last is None:
            source, last = selected, at
        first = at
    return source, first, last, whole_day


def _published(root, symbol, primary):
    directory = root / symbol / "m1" / "day"
    if not SYMBOL_RE.fullmatch(symbol) or any(p.is_symlink() for p in (root, root / symbol, directory.parent, directory)):
        raise ValueError("行情目錄無效")
    last = first = source = None
    for path in sorted(directory.glob("????-??-??.parquet"), reverse=True):
        if path.is_symlink() or not path.is_file():
            raise ValueError("行情文件無效")
        st = path.stat()
        selected, a, b, whole_day = _day_tail(path, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
        if b is None:
            continue
        if last is not None and source != selected:
            break
        if last is None:
            source, last = selected, b
        first = a
        if selected == primary or selected is None or not whole_day:
            break
    if last is None:
        return None
    return {"last_source": source if isinstance(source, str) and SOURCE_RE.fullmatch(source) else None,
            "last_bar_at": last.isoformat(), "takeover_at": first.isoformat() if source != primary else None,
            "basis": "published"}


def _account_server(root, host, now, age):
    if not isinstance(host, str) or not ID_RE.fullmatch(host):
        return None
    directory = root / host / "gateway"
    path = directory / "latest.json"
    if any(p.is_symlink() for p in (root, directory.parent, directory, path)) or not path.is_file():
        return None
    try:
        summary = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(summary, dict) or summary.get("workstation") != host or summary.get("current") is not True:
            return None
        # A running gateway can re-publish an old account after its terminal disconnects.
        ea = summary.get("ea")
        if (not isinstance(ea, dict) or not _fresh(_stamp(ea.get("last_book_at")), now, age)
                or not _fresh(_stamp(summary.get("at")), now, age)):
            return None
        server = summary.get("server")
        if isinstance(server, str) and server.strip():
            return source_id(server)
    except (OSError, ValueError):
        pass
    return None


def _align_ws_newest(newest, primary, known_ws, ws_online, ws_server_id, workstations):
    """過渡期來源對齊：當主來源為工作站時，將同一分鐘的舊券商代號觀測對齊到所屬工作站。"""
    if not newest:
        return newest
    ws_server_id = ws_server_id or {}
    workstations = workstations or {}
    pub_ws = {obs.get("last_source") for obs in newest
              if obs.get("basis") == "published" and obs.get("last_source") in known_ws}
    if len(pub_ws) == 1:
        ws = next(iter(pub_ws))
        aligned = []
        for obs in newest:
            src = obs.get("last_source")
            if (obs.get("basis") == "shadow" and src and src not in known_ws
                    and (ws_server_id.get(ws) == src or workstation_of(src, workstations) == ws)):
                obs = {**obs, "last_source": ws,
                       "takeover_at": None if ws == primary else obs.get("takeover_at")}
            aligned.append(obs)
        return aligned
    if any(obs.get("last_source") in known_ws for obs in newest):
        return newest
    aligned = []
    for obs in newest:
        src = obs.get("last_source")
        if not src:
            aligned.append(obs)
            continue
        target = None
        if primary in ws_online and (ws_server_id.get(primary) == src or workstation_of(src, workstations) == primary):
            target = primary
        else:
            online_matches = [w for w in ws_online if ws_server_id.get(w) == src]
            if len(online_matches) == 1:
                target = online_matches[0]
            else:
                mapped = workstation_of(src, workstations)
                if mapped and mapped in known_ws and (mapped in ws_online or not ws_online):
                    target = mapped
        if target:
            obs = {**obs, "last_source": target,
                   "takeover_at": None if target == primary else obs.get("takeover_at")}
        aligned.append(obs)
    return aligned


def _market_row(symbol, primary, observations, raw, account, now, age, *,
                is_ws_primary=False, known_ws=(), ws_online=(), ws_server_id=None, workstations=None):
    # Prefer the newest observed market minute. A tie with differing actual sources is ambiguous.
    dated = [(at, obs) for obs in observations if (at := _stamp(obs.get("last_bar_at"))) is not None
             and at + MINUTE <= now]
    at = max((t for t, _ in dated), default=None)
    newest = [obs for t, obs in dated if t == at]
    if is_ws_primary:
        newest = _align_ws_newest(newest, primary, known_ws, ws_online, ws_server_id, workstations)
    selected = {obs.get("last_source") for obs in newest}
    source = next(iter(selected)) if len(selected) == 1 else None
    takeover = min((t for obs in newest if (t := _stamp(obs.get("takeover_at"))) is not None), default=None)
    symbol_view = next((s for s in raw.get("symbols", []) if s.get("symbol") == symbol), {})
    last_primary = _stamp(symbol_view.get("last_bar"))
    link = raw.get("state")
    is_closed = symbol_view.get("session_status") == "closed"
    adopted = _fresh(at + MINUTE if at else None, now, age)
    state = "unknown"
    reason = None
    if not is_closed:
        if adopted and source:
            state = "primary" if source == primary else "backup"
        elif at is not None:
            state = "conflict" if len(selected) > 1 and adopted else "stale" if not adopted else "unknown"
    else:
        state = "closed"
    # A valid primary quote for the same minute can lose selection for quality reasons.
    primary_supplied = last_primary is not None and at is not None and last_primary >= at
    other_account = False if is_ws_primary else (account and primary != account and not primary.startswith(account + "-i-"))
    if state != "primary" and not is_closed:
        if state == "backup" and primary_supplied:
            reason = "primary_not_selected"
        elif link == "broker_down":
            reason = "broker_disconnected"
        elif other_account and link != "online":
            reason = "other_account"
        elif link == "offline":
            reason = "heartbeat_timeout"
        elif link == "stopped":
            reason = "receiver_stopped"
        else:
            reason = "unconfirmed"
    stopped_at = None
    if reason in {"other_account", "broker_disconnected", "heartbeat_timeout"}:
        if last_primary is not None and last_primary + MINUTE <= now:
            stopped_at = (last_primary + MINUTE).isoformat()
        elif state == "backup" and takeover is not None:
            stopped_at = takeover.isoformat()
    return {"symbol": symbol, "primary": primary, "state": state, "reason": reason,
            "current_source": source if state in {"primary", "backup"} else None,
            "last_source": source, "last_bar_at": at.isoformat() if at else None,
            "primary_last_bar_at": last_primary.isoformat() if last_primary else None,
            "stopped_at": stopped_at, "takeover_at": takeover.isoformat() if takeover and state == "backup" else None,
            "account_source": account if reason == "other_account" else None,
            "basis": sorted({obs["basis"] for obs in newest}),
            "differing_sources": [{"basis": obs["basis"], "pipeline": obs.get("id"), "source": obs.get("last_source")}
                                  for obs in newest] if len(selected) > 1 else []}


def market_report(server, bridge=None, *, now=None):
    """Status only, never invokes a feed builder, credentials, a remote probe or a qualification."""
    try:
        return _report(server, bridge, now or datetime.now(timezone.utc))
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        # A damaged optional source must not take down the main console page.
        return {"routes": [], "partial": True}


def _effective_policy(server):
    policy = load_policy()
    data_dir = getattr(getattr(server, "app", None), "data_dir", None)
    if data_dir is not None:
        return apply_live_collection(policy, data_dir)
    return policy


def _report(server, bridge, now):
    settings = getattr(server.console, "settings", None) or {}
    partial = False
    if bridge is None:
        try:
            bridge = server.console.bridge_view()
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            bridge, partial = {}, True
    policy = {}
    try:
        policy = _effective_policy(server)
        served = {s: policy["priority"][0] for s in policy["symbols"] if (policy.get("serve") or {}).get(s)}
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError):
        served, partial = {}, True
    policy_served_sources = (served_sources(policy) if policy.get("serve_as_source")
                             else set(policy.get("serve_as_sources") or ()))
    try:
        routes = {s: r["primary"] for s, r in load_routes().items() if r.get("enabled") and r["mode"] == "failover"}
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError):
        routes, partial = {}, True
    routes.update(served)
    observed = {symbol: [] for symbol in routes}
    shadow = shadow_directory(server)
    try:
        names = pipeline_ids(shadow)
    except LedgerReadError:
        names, partial = [], True
    for name in names:
        try:
            history = source_history(shadow, name, full=False)
        except LedgerReadError:
            partial = True
            continue
        symbol = history["symbol"]
        allowed_cfg_sources = (({routes[symbol]} | policy_served_sources) if symbol in served
                               else ({routes[symbol]} if symbol in routes else set()))
        if (history["simulated"] or symbol not in routes or history["configured_source"] not in allowed_cfg_sources
                or history["pipeline_state"] not in {"current", "running", "active", "ok"}):
            continue
        observed[symbol].append({**history, "basis": "shadow"})
    master = _directory(server, "master", "FX_MASTER_DIR", (settings.get("master") or {}).get("dir"))
    for symbol, primary in served.items():
        try:
            last = _published(master, symbol, primary)
        except (OSError, ValueError, KeyError, TypeError):
            partial = True
            continue
        if last:
            observed[symbol].append(last)
    sources = {s["id"]: s for s in bridge.get("sources", []) if s.get("id")}
    bridge_settings = settings.get("bridge") or {}
    workstations = bridge_settings.get("source_workstations") or {}
    pull_hosts = (((settings.get("edge") or {}).get("pull") or {}).get("hosts") or {})
    known_ws = set(workstations.values()) | set(pull_hosts) | {"windows-office", "windows-mt4"}
    edge = _directory(server, "edge", "FX_EDGE_PULL_DIR",
                      ((settings.get("edge") or {}).get("pull") or {}).get("data_dir"))
    age = max(SHADOW_STALE_SECONDS, float(bridge_settings.get("live_max_delay_s") or 180))
    accounts = {}

    def account_for(host):
        if host not in accounts:
            accounts[host] = _account_server(edge, host, now, age)
        return accounts[host]

    ws_server_id = {}
    ws_online = set()
    for ws in known_ws:
        entry = sources.get(ws) or next(
            (s for sid, s in sources.items() if s.get("workstation") == ws or sid.startswith(ws + "-i-")), None)
        if entry:
            if entry.get("state") == "online":
                ws_online.add(ws)
            if entry.get("server"):
                ws_server_id[ws] = source_id(entry["server"])
        if ws not in ws_server_id:
            acc_srv = account_for(ws)
            if acc_srv:
                ws_server_id[ws] = acc_srv
    result = []
    for symbol, primary in sorted(routes.items()):
        host = workstation_of(primary, workstations)
        is_ws_primary = primary in known_ws
        raw_primary = sources.get(primary)
        if raw_primary is None and is_ws_primary:
            raw_primary = next((s for sid, s in sources.items()
                                if s.get("workstation") == primary or sid.startswith(primary + "-i-")), {})
        result.append(_market_row(symbol, primary, observed[symbol], raw_primary or {}, account_for(host), now, age,
                                  is_ws_primary=is_ws_primary, known_ws=known_ws, ws_online=ws_online,
                                  ws_server_id=ws_server_id, workstations=workstations))
    return {"routes": result, "partial": partial}


def _drill_paused(edge, host, now):
    from ..diag.edge_evidence import host_directory
    from ..diag.pause_health import pause_health
    from ..edge.pull_drill import read_object

    try:
        directory = host_directory(edge, host)
        if directory.is_symlink() or (directory / "alarm.json").exists():
            return False
        report = read_object(directory / "pull_status.json")
        return (report.get("host") == host and report.get("state") == "drill_paused" and
                pause_health(directory, report, now.timestamp())[0] == "drill_paused")
    except (OSError, ValueError, TypeError):
        return False


def _collection_state(bridge, settings, symbols, now):
    """從接收端逐品種核實實收進度，不要求品種已有策略或主 K。"""
    cfg = settings.get("bridge") or {}
    timeout = 3 * float(cfg.get("heartbeat_s", 10))
    delay = float(cfg.get("live_max_delay_s", 180))
    states = dict.fromkeys(symbols, "unknown")
    for source in bridge.get("sources", []):
        sid = source.get("id")
        if not isinstance(sid, str) or not SOURCE_RE.fullmatch(sid):
            continue
        online = (quote_source_key(settings, sid, source) and not simulated_source(sid, source)
                  and bridge.get("running") is True
                  and source.get("state") == "online" and source.get("connected") is True
                  and _fresh(_stamp(source.get("last_heartbeat")), now, timeout))
        for item in source.get("symbols", []):
            symbol = item.get("symbol")
            if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol):
                continue
            states.setdefault(symbol, "unknown")
            if not online or states[symbol] == "receiving":
                continue
            session = item.get("session_status")
            if session == "closed":
                states[symbol] = "closed"
                continue
            at = _stamp(item.get("last_live_bar"))
            if (session == "open" and at and not at.second and not at.microsecond
                    and MINUTE <= now - at <= MINUTE + timedelta(seconds=delay)
                    and not (item.get("history_check") or {}).get("suspect_shift")):
                states[symbol] = "receiving"
    return states


def data_report(server, *, now=None):
    """只投影已收盤的回傳時間。接收、採用、研究歷史各有自己的進度。"""
    now = now or datetime.now(timezone.utc)
    try:
        bridge = server.console.bridge_view()
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        bridge = {}
    feed = market_report(server, bridge, now=now)
    if not bridge:
        feed["partial"] = True
    receipts, connections = {}, {"devices": []}
    try:
        settings = getattr(server.console, "settings", None) or {}
        mapping = (settings.get("bridge") or {}).get("source_workstations") or {}
        edge = _directory(server, "edge", "FX_EDGE_PULL_DIR",
                          ((settings.get("edge") or {}).get("pull") or {}).get("data_dir"))
        from .device_links import device_view
        connections = device_view(server, settings, edge, bridge, now, _drill_paused)
        policy = _effective_policy(server)
        for route in feed["routes"]:
            symbol, primary = route["symbol"], route["primary"]
            allowed = policy["priority"] if symbol in policy["symbols"] else [primary]
            latest = {}
            for source in bridge.get("sources", []):
                name = source.get("id")
                if name not in allowed:
                    continue
                for item in source.get("symbols", []):
                    at = _stamp(item.get("last_bar"))
                    if (item.get("symbol") == symbol and at and not at.second and not at.microsecond
                            and at + MINUTE <= now):
                        latest[name] = at + MINUTE
            received = max(latest.values(), default=None)
            adopted = _stamp(route.get("last_bar_at"))
            host = workstation_of(primary, mapping)
            paused = (route["state"] in {"unknown", "stale"} and host and
                      not _fresh(received, now, SHADOW_STALE_SECONDS) and _drill_paused(edge, host, now))
            receipts[symbol] = {"received_close": received.isoformat() if received else None,
                                "adopted_close": (adopted + MINUTE).isoformat() if adopted else None,
                                "drill_paused": bool(paused),
                                "by_source": {s: t.isoformat() for s, t in latest.items()}}
    except (AttributeError, OSError, KeyError, TypeError, ValueError, OverflowError, yaml.YAMLError):
        feed["partial"] = True
    try:
        collection = _collection_state(bridge, getattr(server.console, "settings", None) or {},
                                       getattr(server.console, "history_symbols", {}), now)
    except (AttributeError, OSError, KeyError, TypeError, ValueError, OverflowError):
        collection = {}
    return {"market_feed": feed, "receipts": receipts, "connections": connections,
            "collection_state": collection}


def evidence_for(root, name, *, strategy=None, version=None, until=None, enrolled=None):
    try:
        report = source_history(root, name, until=until)
        if strategy is not None and (report["strategy"] != strategy or report["version"] != version):
            raise LedgerReadError("影子版本已更替")
        if enrolled is not None and _stamp(report["start"]) != _stamp(enrolled):
            raise LedgerReadError("影子加入時間不符")
        if until is not None and _stamp(report["as_of"]) != _stamp(until):
            raise LedgerReadError("影子帳本尚未覆蓋所需時段")
        return report
    except LedgerReadError:
        return {"id": name, "available": False}

def _proof_text(report):
    name = report["id"]
    if not report.get("available"):
        return f"{name} 的行情來源暫無法核實"
    if not report["total_minutes"]:
        return f"{name} 尚無加入後的行情"
    shares = "、".join(f"{item['source'] or '未記錄來源'} {item['share']:.1%}（{item['minutes']} 根）"
                      for item in report["sources"])
    ranges = "、".join(f"{row['source']} {row['start'][:16].replace('T', ' ')} 至 "
                      f"{row['end_exclusive'][:16].replace('T', ' ')}" for row in report["backup_intervals"])
    return f"{name} 行情來源占比 {shares}。備援接手時段（UTC，終點不含）{ranges or '無'}"


def qualification_view(mounts, code, root):
    """Observe the proof returned by the existing judge once, within this GET request only."""
    from copy import copy
    from .live_mounts import shadow_ready

    recorded = {}
    judge_shadow = mounts._judge_kw.get("shadow_fn") or shadow_ready

    def capture(strategy, version):
        verdict = judge_shadow(strategy, version)
        if isinstance(verdict, dict) and verdict.get("passed") is True and isinstance(verdict.get("proof"), dict):
            recorded.update(verdict["proof"])
        return verdict

    view = copy(mounts)
    view._judge_kw = {**mounts._judge_kw, "shadow_fn": capture}
    status, result = view.strategy_view(code)
    proven = recorded.get("shadow_pipeline")
    candidates = result.get("shadow_pipelines", [])
    summaries = []
    for name in ([proven] if proven in candidates else candidates):
        history = evidence_for(root, name, strategy=code, version=result.get("version"),
                               until=recorded.get("shadow_as_of") if name == proven else None,
                               enrolled=recorded.get("shadow_start") if name == proven else None)
        if not history.get("simulated"):
            summaries.append(history)
    result["shadow_source_evidence"] = {"proof_pipeline": proven, "proof_as_of": recorded.get("shadow_as_of"),
                                        "pipelines": summaries}
    if summaries:
        text = "。".join(_proof_text(row) for row in summaries)
        result["checks"] = [{**row, "detail": f"{row['detail']}。{text}"}
                            if row["key"] == "shadow" else row for row in result["checks"]]
    return status, result
