"""接收端邏輯（與 HTTP 無關，便於測試）：校驗之後的換算、去重落盤、缺口、狀態文件。

調用方（httpd.py）先做大小、令牌、來源 IP 檢查，再把請求體交給 Receiver.handle(path, body, ip)，
得到 (HTTP 狀態碼, 回應對象)。所有處理在一把鎖裡串行，落盤只有這一個寫者。
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from ..data.quality import open_mask
from ..data.resample import trading_day_bounds
from . import collection, protocol
from .livestore import LiveStore, dedup, empty_frame, normalize, source_id, workstation_id
from .spread import DEFAULT_LOOKBACK_DAYS, reconstruct_backfill_asks
from .timeconv import DEFAULT_DST_ZONES, OffsetHistory, fmt_offset, round_offset

STATE_VERSION = 1
RECENT_REJECTS = 20
ASK_GIVE_UP = 5                   # 同一個缺口最多向 EA 要幾次


@dataclass
class BridgeConfig:
    bind: str = "127.0.0.1"
    port: int = 8790
    token: str | None = None
    allow_ips: list = field(default_factory=list)
    max_body_kb: int = 512
    max_bars: int = 1000
    heartbeat_s: int = 10
    symbol_map: dict = field(default_factory=dict)          # 券商品種名 → 系統品種名
    backfill_days: int = 7
    gap_min_minutes: int = 1
    live_max_delay_s: int = 180
    future_tol_s: int = 120
    clock_skew_warn_s: int = 120
    jump_pct: float = 0.5
    dst_zones: tuple = DEFAULT_DST_ZONES
    history_check: bool = True

    @classmethod
    def from_settings(cls, st: dict, token: str | None = None) -> "BridgeConfig":
        b = dict(st or {})
        kw = {k: b[k] for k in ("bind", "port", "max_body_kb", "max_bars", "heartbeat_s", "backfill_days",
                                "gap_min_minutes", "live_max_delay_s", "future_tol_s", "clock_skew_warn_s",
                                "jump_pct", "history_check") if b.get(k) is not None}
        kw["allow_ips"] = list(b.get("allow_ips") or [])
        kw["symbol_map"] = {str(k): str(v) for k, v in (b.get("symbol_map") or {}).items()}
        if b.get("dst_zones"):
            kw["dst_zones"] = tuple(b["dst_zones"])
        return cls(token=token, **kw)


def _iso(epoch: float | None) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def _epoch(ts) -> int:
    return int(pd.Timestamp(ts).timestamp())


def atomic_write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp-{os.getpid()}"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class Receiver:
    # 操作員回補對賬（operations.bridge_reconcile）是 Mac 端功能，且依賴 POSIX 的 fcntl；工作站本機接收端（fx.edge）關掉它。
    operator_reconcile = True

    def __init__(self, cfg: BridgeConfig, symbols: dict, live_dir: Path, state_path: Path, *,
                 hist_data_dir: Path | None = None, log_path: Path | None = None, now=time.time,
                 listen: str = "", workstation: str | None = None, collection_path: Path | None = None):
        self.cfg = cfg
        self.symbols = symbols
        self.store = LiveStore(live_dir)
        self.state_path = Path(state_path)
        self.log_path = Path(log_path) if log_path else self.state_path.with_name("bridge.log")
        self.hist_data_dir = Path(hist_data_dir) if hist_data_dir else None
        if collection_path is not None:
            self.collection_path = Path(collection_path)
        elif self.hist_data_dir is not None:
            self.collection_path = collection.mac_collection_path(self.hist_data_dir)
        else:
            self.collection_path = self.state_path.parent / "live_collection.json"
        self._collection_cache = collection.CollectionCache(
            self.collection_path, base_symbol_map=cfg.symbol_map, base_symbols=symbols,
        )
        self.now = now
        self._wall_clock = now
        self.workstation = workstation_id(workstation) if workstation is not None else None
        self.lock = threading.RLock()
        self._win: dict = {}
        self._hist_cache: dict = {}
        self._last_write = 0.0
        self._replaying = False          # 正在以 now_override 處理補送請求
        self.store.clean_tmp()
        st = self._load_state()
        self.state = {
            "version": STATE_VERSION, "pid": os.getpid(), "listen": listen, "started_at": _iso(now()),
            "updated_at": _iso(now()), "running": True, "stopped_at": None,
            "config": st["config"] if isinstance(st.get("config"), dict) else {},
            "symbol_enabled_at": st["symbol_enabled_at"] if isinstance(st.get("symbol_enabled_at"), dict) else {},
            "rejects": st.get("rejects") or {"count": 0, "recent": []},
            "unmapped": st.get("unmapped") or {},
            "sources": st.get("sources") or {},
        }
        self.state["config"] = self._config_summary()

    def _active_collection(self) -> tuple[dict[str, str], dict[str, dict], list[str], str]:
        smap, specs, wanted, rev = self._collection_cache.get()
        cfg = self.state["config"]
        if cfg.get("symbols_rev") != rev or cfg.get("symbol_map") != smap:
            previous = cfg.get("symbol_map")
            if isinstance(previous, dict):
                # 重啟也要接續上次的開關。停收期間即使沒有 EA 心跳，重新啟用仍需新的實報。
                since = self.state["symbol_enabled_at"]
                changed_at = self._wall_clock()
                self.state["symbol_enabled_at"] = {
                    brk: since[brk] if previous.get(brk) == sym else changed_at
                    for brk, sym in smap.items() if brk in since or previous.get(brk) != sym
                }
                for source in self.state["sources"].values():
                    reported = source.get("reported_symbols")
                    if isinstance(reported, dict):
                        source["reported_symbols"] = {brk: sym for brk, sym in reported.items()
                                                      if smap.get(brk) == sym}
            cfg["symbol_map"] = dict(smap)
            cfg["wanted_symbols"] = list(wanted)
            cfg["symbols_rev"] = rev
        return smap, specs, wanted, rev

    # ── 狀態文件 ─────────────────────────────────────────
    def _load_state(self) -> dict:
        try:
            d = json.loads(self.state_path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) and d.get("version") == STATE_VERSION else {}
        except (OSError, ValueError):
            return {}

    def _config_summary(self) -> dict:
        c = self.cfg
        smap, _, wanted, rev = self._active_collection()
        return {"bind": c.bind, "port": c.port, "token": bool(c.token), "allow_ips": len(c.allow_ips),
                "symbol_map": dict(smap), "wanted_symbols": list(wanted), "symbols_rev": rev,
                "heartbeat_s": c.heartbeat_s, "backfill_days": c.backfill_days,
                "live_max_delay_s": c.live_max_delay_s, "stale_after_s": 3 * c.heartbeat_s,
                "clock_skew_warn_s": c.clock_skew_warn_s, "gap_min_minutes": c.gap_min_minutes}

    def write_state(self, force: bool = False, running: bool = True):
        with self.lock:
            t = self.now()
            if not force and t - self._last_write < 0.5:
                return
            self._last_write = t
            self.state["updated_at"] = _iso(t)
            self.state["running"] = running
            if not running:
                self.state["stopped_at"] = _iso(t)
            atomic_write_text(self.state_path, json.dumps(self.state, ensure_ascii=False, indent=1, default=str))

    def _log(self, line: str):
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(f"{_iso(self.now())} {line}\n")
        except OSError:
            pass

    def reject(self, reason: str, *, ip: str = "", path: str = "", source: str | None = None, sym: str | None = None):
        """記一次拒收（全局，以及來源已知時記在來源下）。"""
        with self.lock:
            rec = {"at": _iso(self.now()), "reason": reason, "ip": ip, "path": path, "sym": sym}
            known = source is not None and source in self.state["sources"]     # 不為沒見過的來源憑空建條目
            for box in [self.state["rejects"]] + ([self._src(source)["rejects"]] if known else []):
                box["count"] = box.get("count", 0) + 1
                box["recent"] = ([rec] + box.get("recent", []))[:RECENT_REJECTS]
            if known and protocol.PATHS.get(path) == "bars" and not self._older_replay(source, self.now()):
                # EA 存活（last_seen）照舊；行情包被拒另記連續次數，免得「每包都拒」仍顯示正常（審計 A4）
                s = self._src(source)
                s["bars_reject_streak"] = int(s.get("bars_reject_streak") or 0) + 1
                s["last_bars_reject"] = {"at": rec["at"], "reason": reason, "sym": sym}
            self._log(f"拒收 {ip} {path} {source or ''} {sym or ''}：{reason}")
        self.write_state()

    # ── 入口 ─────────────────────────────────────────────
    def handle(self, path: str, body: bytes, ip: str = "", now_override: float | None = None,
               *, workstation: str | None = None) -> tuple[int, dict]:
        """now_override：補送的請求（工作站寄件匣轉來）以工作站的原始接收時刻計算。
        不給時與原行為逐位元相同；給了就在鎖內暫時把時鐘換成那個時刻，處理完再換回並按真時鐘寫狀態。"""
        ws = workstation_id(workstation) if workstation else self.workstation
        if now_override is None:
            return self._handle(path, body, ip, workstation=ws)
        t = float(now_override)
        with self.lock:
            real = self.now
            self.now = lambda: t
            self._replaying = True
            try:
                out = self._handle(path, body, ip, workstation=ws)
            finally:
                self.now = real
                self._replaying = False
            self.write_state()
            return out

    def _handle(self, path: str, body: bytes, ip: str = "", *, workstation: str | None = None) -> tuple[int, dict]:
        kind = protocol.PATHS.get(path)
        if kind is None:
            return 404, {"ok": False, "error": "沒有這個路徑"}
        src = sym = None
        try:
            obj = protocol.parse_json(body)
            if isinstance(obj.get("sym"), str):
                sym = obj["sym"][:32]
            src_obj = obj.get("source")
            if isinstance(src_obj, dict):
                inst = src_obj.get("instance")
                if workstation:
                    src = source_id(workstation, inst)
                elif isinstance(src_obj.get("server"), str) and src_obj["server"].strip():
                    src = source_id(src_obj["server"], inst)
            elif workstation:
                src = workstation
            protocol.validate(kind, obj, max_bars=self.cfg.max_bars)
            src = source_id(workstation or obj["source"]["server"], obj["source"].get("instance"))
            with self.lock:
                out = getattr(self, "_on_" + kind)(obj, src, ip, workstation=workstation)
        except protocol.ProtocolError as e:
            self.reject(e.reason, ip=ip, path=path, source=src, sym=sym)
            return e.status, {"ok": False, "error": e.reason}
        self.write_state()
        return 200, out

    # ── 來源與品種的狀態 ────────────────────────────────
    def _src(self, src: str) -> dict:
        s = self.state["sources"].setdefault(src, {})
        s.setdefault("symbols", {})
        s.setdefault("rejects", {"count": 0, "recent": []})
        s.setdefault("offset", {"segments": [], "pending": None, "changes": []})
        return s

    def _hist(self, src: str) -> OffsetHistory:
        o = self._src(src)["offset"]
        return OffsetHistory(o.get("segments"), o.get("pending"), self.cfg.dst_zones)

    def _save_hist(self, src: str, h: OffsetHistory):
        o = self._src(src)["offset"]
        o["segments"], o["pending"] = h.segments, h.pending
        o["current"] = h.current
        o["current_label"] = fmt_offset(h.current)

    def _sym(self, src: str, sym: str) -> dict:
        s = self._src(src)["symbols"].setdefault(sym, {})
        s.setdefault("counts", {"live": 0, "backfill": 0, "late": 0, "uncertain": 0, "replaced": 0, "ignored": 0})
        s.setdefault("gaps", {})
        s.setdefault("source_empty", [])
        s.setdefault("jumps", {"count": 0, "recent": []})
        return s

    def _older_replay(self, src: str, now: float) -> bool:
        """寄件匣的原始接收時間可能早於已處理的報到、心跳或換登入。"""
        if not self._replaying:
            return False
        source = self.state["sources"].get(src) or {}
        last_packet = (source.get("offset") or {}).get("packet_last") or {}
        # last_seen 相容舊介面，只保留到秒。新封包的接收時間可比較同一秒內的多次上報。
        for stamp in (last_packet.get("at"), source.get("symbols_reported_at"), source.get("last_seen")):
            if isinstance(stamp, str):
                try:
                    if now < datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp():
                        return True
                except (ValueError, OverflowError, OSError):
                    continue
        return False

    def _record_symbol_report(self, src: str, now: float, reported: dict[str, str]):
        source = self._src(src)
        if self._replaying:
            since = self.state["symbol_enabled_at"]
            reported = {brk: sym for brk, sym in reported.items() if now >= since.get(brk, 0)}
        source["reported_symbols"] = reported
        source["symbols_reported_at"] = datetime.fromtimestamp(now, timezone.utc).isoformat()

    def _touch_source(self, obj: dict, src: str, now: float, kind: str, *, workstation: str | None = None):
        s = self._src(src)
        if workstation:
            s["workstation"] = workstation
        prev_server = s.get("server")
        new_server = obj["source"]["server"]
        if prev_server is not None and prev_server != new_server:
            entry = {
                "at": _iso(now),
                "from_server": prev_server,
                "to_server": new_server,
                "company": obj["source"]["company"],
            }
            s["server_switches"] = ([entry] + list(s.get("server_switches") or []))[:RECENT_REJECTS]
            s["reported_symbols"] = {}
            s["symbols_reported_at"] = None
            # 切換到不同券商伺服器時清空舊時差分段與待確認狀態，避免用舊時區換算新券商補發根
            off_state = s["offset"]
            off_state["segments"] = []
            off_state["pending"] = None
            off_state.pop("current", None)
            off_state.pop("current_label", None)
        s["server"] = new_server
        s["company"] = obj["source"]["company"]
        if obj["source"].get("instance"):
            s["instance"] = obj["source"]["instance"]
        s["ea"] = obj["ea"]
        s.setdefault("first_seen", _iso(now))
        s["last_seen"] = _iso(now)
        s["last_" + kind] = _iso(now)
        s["clock_skew_s"] = int(obj["times"]["gmt"] - now)
        s["pc_tz_s"] = int(obj["times"]["local"] - obj["times"]["gmt"])
        raw = obj["times"]["server"] - obj["times"]["gmt"]
        r, resid = round_offset(raw)
        s["offset"]["packet_last"] = {"raw": raw, "rounded": r, "residual": resid,
                                      "at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                                      "label": fmt_offset(r) if r is not None else "不可靠"}
        return r

    def _server_switch_floor(self, src: str) -> pd.Timestamp | None:
        switches = self._src(src).get("server_switches") or ()
        if not switches:
            return None
        first = switches[0]
        raw = first.get("at") if isinstance(first, dict) else None
        if not raw:
            return None
        try:
            ts = pd.Timestamp(raw)
        except (TypeError, ValueError):
            return None
        if pd.isna(ts):
            return None
        return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")

    def _packet_anchor(self, r: int | None, obj: dict) -> list:
        """包頭時差當單點觀測：只在取整可靠時用（週末 TimeCurrent 停住時殘差大，自然被排除）。"""
        return [] if r is None else [(r, obj["times"]["gmt"])]

    def _map(self, brk: str) -> str | None:
        smap, specs, _, _ = self._active_collection()
        sym = smap.get(brk)
        return sym if sym in specs else None

    def _check_digits(self, src: str, sym: str, digits: int, point: float, brk: str):
        _, specs, _, _ = self._active_collection()
        s = self._sym(src, sym)
        want = (specs.get(sym) or {}).get("digits")
        s["broker_symbol"], s["digits_ea"], s["point"], s["digits_cfg"] = brk, digits, point, want
        s["digits_mismatch"] = want is not None and int(want) != digits

    # ── hello ───────────────────────────────────────────
    def _on_hello(self, obj: dict, src: str, ip: str, *, workstation: str | None = None) -> dict:
        now = self.now()
        smap, specs, wanted, rev = self._active_collection()
        need, reject = {}, {}
        reply = {"ok": True, "source": src, "need": need, "reject": reject, "heartbeat_s": self.cfg.heartbeat_s,
                 "max_bars": self.cfg.max_bars, "wanted_symbols": list(wanted), "symbols_rev": rev}
        if self._older_replay(src, now):
            return reply
        r = self._touch_source(obj, src, now, "hello", workstation=workstation)
        ea_days = obj["backfill_days"]
        reported = {}
        for it in obj["symbols"]:
            brk = it["sym"]
            sym = smap.get(brk)
            if sym not in specs:
                reject[brk] = "品種未映射：在 config/settings.yaml 的 bridge.symbol_map 加上這個券商品種名"
                u = self.state["unmapped"].setdefault(brk, {"count": 0})
                u["count"] += 1
                u["last_at"], u["source"] = _iso(now), src
                continue
            reported[brk] = sym
            self._check_digits(src, sym, it["digits"], it["point"], brk)
            n = self._need_from(src, sym, now, r, days=min(ea_days, self.cfg.backfill_days), include_tail=True)
            need[brk] = n
        self._record_symbol_report(src, now, reported)
        return reply

    # ── heartbeat ───────────────────────────────────────
    def _on_heartbeat(self, obj: dict, src: str, ip: str, *, workstation: str | None = None) -> dict:
        now = self.now()
        smap, specs, wanted, rev = self._active_collection()
        need = {}
        reply = {"ok": True, "need": need, "wanted_symbols": list(wanted), "symbols_rev": rev}
        if self._older_replay(src, now):
            return reply
        r = self._touch_source(obj, src, now, "heartbeat", workstation=workstation)
        s = self._src(src)
        s["connected"] = obj["connected"]
        s["queue"], s["dropped"] = obj["queue"], obj["dropped"]
        # A local operator intent is consumed only while this ordinary
        # authenticated heartbeat is already under Receiver.lock.  It merely
        # requeues existing eligible gaps; the normal `need` response remains
        # the only path by which the EA is asked to send bars.
        # 補送的舊心跳不消費操作員意圖：回應不會到 EA，且以舊時刻判讀會把新請求誤判成「來自未來」
        if not self._replaying and self.operator_reconcile:
            from ..operations.bridge_reconcile import consume_pending
            consume_pending(self, only_source=src)
        h = self._hist(src)
        off = h.current if h.current is not None else r
        reported = {}
        for it in obj["symbols"]:
            brk = it["sym"]
            sym = smap.get(brk)
            if sym not in specs:
                continue
            reported[brk] = sym
            ss = self._sym(src, sym)
            ss["last_tick"] = _iso(it["tick"] - off) if (it["tick"] and off is not None) else None
            ss["bid_now"], ss["spread_now"] = it["bid"], it["spread"]
            n = self._need_from(src, sym, now, r, days=self.cfg.backfill_days, include_tail=False)
            if n:
                need[brk] = n
        self._record_symbol_report(src, now, reported)
        return reply

    # ── bars ────────────────────────────────────────────
    def _on_bars(self, obj: dict, src: str, ip: str, *, workstation: str | None = None) -> dict:
        now = self.now()
        brk = obj["sym"]
        sym = self._map(brk)
        if sym is None:
            u = self.state["unmapped"].setdefault(brk, {"count": 0})
            u["count"] += 1
            u["last_at"], u["source"] = _iso(now), src
            raise protocol.ProtocolError(f"品種 {brk} 未映射（config/settings.yaml 的 bridge.symbol_map），整包拒收", 422)
        older = self._older_replay(src, now)
        current_server = self._src(src).get("server")
        same_login = current_server in (None, obj["source"]["server"])
        past_login = older and not same_login
        h = self._hist(src) if same_login else OffsetHistory(zones=self.cfg.dst_zones)
        r, _ = round_offset(obj["times"]["server"] - obj["times"]["gmt"])
        anchor = self._packet_anchor(r, obj)
        point, digits = obj["point"], obj["digits"]
        rows, unc = [], []
        changes = []
        late = 0
        # 先過一遍時間（未來根整包拒收），再動狀態
        plan = []
        for b in obj["bars"]:
            if b["bf"] == 0:
                off, _ = round_offset(b["off"])
                if off is None:
                    plan.append(("unc", b, None, "實時根的時差原值不可靠（TimeCurrent 可能停住）"))
                    continue
                utc = b["t"] - off
                plan.append(("live", b, (utc, off), None))
            else:
                utc, off = h.resolve(b["t"], anchor)
                if utc is None:
                    plan.append(("unc", b, None, "補發根跨越時差變化或在觀測範圍外有夏令時切換，換算不了"))
                    continue
                plan.append(("bf", b, (utc, off), None))
        for kind, b, uo, _ in plan:
            if uo and uo[0] + 60 > now + self.cfg.future_tol_s:
                raise protocol.ProtocolError(
                    f"K 線換算成 UTC 後在未來（{_iso(uo[0])}，比本機時鐘晚 {int(uo[0] + 60 - now)} 秒）：時差可能錯了，整包拒收")
        if not older:
            self._touch_source(obj, src, now, "bars", workstation=workstation)
            self._check_digits(src, sym, obj["digits"], obj["point"], brk)
        ss = self._sym(src, sym)
        backfill_before = int(ss["counts"].get("backfill", 0))
        for kind, b, uo, why in plan:
            if kind == "unc":
                unc.append({"time_server": b["t"], "bid_open": b["o"], "bid_high": b["h"], "bid_low": b["l"],
                            "bid_close": b["c"], "ticks": b["v"], "point": point, "digits": digits,
                            "recv_time": pd.Timestamp(now, unit="s", tz="UTC"), "offset_now_s": h.current if h.current is not None else (r or 0),
                            "reason": why})
                continue
            utc, off = uo
            live = kind == "live"
            if live:
                ch = h.observe(off, utc + 60)
                if ch == "changed":
                    changes.append({"at": _iso(utc), "to": off, "label": fmt_offset(off)})
                if now - (utc + 60) > self.cfg.live_max_delay_s:
                    late += 1
                sp = b["sp"]
                ask_pts, rule = float(sp["avg"]), "live_avg"
                reference_n = reference_sessions = 0
            else:
                ask_pts, rule = np.nan, "missing_prior_session_spread"
                reference_n = reference_sessions = 0
            row = {"time": pd.Timestamp(utc, unit="s", tz="UTC"), "ticks": b["v"], "backfill": not live,
                   "ask_rule": rule, "ask_spread_pts": ask_pts, "point": point, "digits": digits,
                   "ask_reference_n": reference_n, "ask_reference_sessions": reference_sessions,
                   "recv_time": pd.Timestamp(now, unit="s", tz="UTC"), "offset_s": off,
                   "offset_from": "bar" if live else "history", "time_server": b["t"]}
            for f, k in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c")):
                row[f"bid_{f}"] = b[k]
                row[f"ask_{f}"] = round(b[k] + ask_pts * point, digits) if np.isfinite(ask_pts) else np.nan
            if live:
                row.update(spread_close=b["sp"]["c"], spread_max=b["sp"]["max"], spread_avg=b["sp"]["avg"],
                           spread_n=b["sp"]["n"])
            else:
                row.update(spread_close=np.nan, spread_max=np.nan, spread_avg=np.nan, spread_n=0)
            rows.append(row)
        if not past_login:
            self._save_hist(src, h)
            if changes:
                self._src(src)["offset"]["changes"] = (self._src(src)["offset"].get("changes", []) + changes)[-20:]
        counts = {"added": 0, "replaced": 0, "ignored": 0}
        if rows:
            df = normalize(pd.DataFrame(rows))
            if bool(df["backfill"].any()):
                first_backfill = df.loc[df["backfill"], "time"].min()
                lookback_start = first_backfill - pd.Timedelta(days=DEFAULT_LOOKBACK_DAYS)
                switch_floor = self._server_switch_floor(src)
                read_start = (
                    max(lookback_start, switch_floor - pd.Timedelta(days=1))
                    if switch_floor is not None
                    else lookback_start
                )
                # 舊登入的補送包仍落盤，現用券商的時差與點差不能當作舊券商的依據。
                context = empty_frame() if past_login else self.store.read(src, sym, start=read_start)
                # Only observed live rows can serve as prior-session spread
                # samples; never spend time recalculating older backfills.
                context = context.loc[~context["backfill"]]
                if switch_floor is not None and len(context):
                    recv_ts = pd.to_datetime(context["recv_time"], utc=True, errors="coerce")
                    context = context.loc[(context["time"] >= switch_floor) & (recv_ts.isna() | (recv_ts >= switch_floor))]
                if len(context) and "digits" in context.columns:
                    context = context.loc[context["digits"] == digits]
                _, specs, _, _ = self._active_collection()
                session = (specs.get(sym) or self.symbols.get(sym) or {}).get("session")
                combined = pd.concat([context, df], ignore_index=True)
                rebuilt = reconstruct_backfill_asks(combined, session or {})
                df = normalize(rebuilt.iloc[len(context):].reset_index(drop=True))
            self._continuity(src, sym, df)
            counts = self.store.write(src, sym, df)
            self._win_add(src, sym, df)
            nl = int((~df["backfill"]).sum())
            ss["counts"]["live"] += nl
            ss["counts"]["backfill"] += len(df) - nl
            ss["counts"]["replaced"] += counts["replaced"]
            ss["counts"]["ignored"] += counts["ignored"]
            lv = df[~df["backfill"]]
            if len(lv):
                last = lv["time"].max()
                ss["last_live_bar"] = last.isoformat()
                ss["delay_s"] = round(now - (last.timestamp() + 60), 1)
        ss["counts"]["late"] += late
        if unc:
            ss["counts"]["uncertain"] += self.store.write_uncertain(src, sym, pd.DataFrame(unc))
            ss["uncertain_last"] = {"at": _iso(now), "n": len(unc), "from_server": unc[0]["time_server"],
                                    "to_server": unc[-1]["time_server"], "reason": unc[0]["reason"]}
        # range 宣稱：EA 已把這段歷史裡有的根全發了 ⟹ 範圍內仍缺的分鐘是 MT4 那邊本來就沒有（無報價）
        cur = h.current if h.current is not None else r
        if cur is not None:
            a, b2 = obj["range"]["from"] - cur, obj["range"]["to"] - cur + 60
            se = ss["source_empty"]
            se.append([a, b2])
            ss["source_empty"] = _merge_ranges(se, keep_after=now - (self.cfg.backfill_days + 2) * 86400)
        self._refresh_symbol(src, sym, now)
        if self.operator_reconcile:
            from ..operations.bridge_reconcile import observe_backfill
            observe_backfill(self, src, sym, backfill_before,
                             int(ss["counts"].get("backfill", 0)), [])
        if not older:
            src_state = self._src(src)
            src_state["bars_reject_streak"] = 0
            src_state["last_accepted_bars"] = _iso(now)
        out = {"ok": True, **counts, "uncertain": len(unc), "late": late}
        n = self._need_from(src, sym, now, r, days=self.cfg.backfill_days, include_tail=False)
        out["need"] = {brk: n} if n else {}
        return out

    # ── 窗口、缺口、今日統計 ─────────────────────────────
    def _win_get(self, src: str, sym: str) -> pd.DataFrame:
        k = (src, sym)
        if k not in self._win:
            start = pd.Timestamp(self.now() - (self.cfg.backfill_days + 2) * 86400, unit="s", tz="UTC")
            try:
                self._win[k] = self.store.read(src, sym, start=start)
            except ValueError:
                self._win[k] = empty_frame()
        return self._win[k]

    def _win_add(self, src: str, sym: str, df: pd.DataFrame):
        w = self._win_get(src, sym)
        start = pd.Timestamp(self.now() - (self.cfg.backfill_days + 2) * 86400, unit="s", tz="UTC")
        m = dedup(pd.concat([w, df], ignore_index=True)) if len(w) else dedup(df)
        self._win[(src, sym)] = m[m["time"] >= start].reset_index(drop=True)

    def _gap_runs(self, src: str, sym: str, now: float) -> list[tuple[int, int]]:
        """窗口內交易時段裡缺的分鐘，連成 [起, 止)（UTC 秒）；只看第一根到最後一根之間。"""
        w = self._win_get(src, sym)
        if len(w) < 2:
            return []
        t0 = max(w["time"].min(), pd.Timestamp(now - self.cfg.backfill_days * 86400, unit="s", tz="UTC").floor("min"))
        t1 = w["time"].max()
        if t1 <= t0:
            return []
        grid = pd.date_range(t0, t1, freq="1min")
        _, specs, _, _ = self._active_collection()
        spec = specs.get(sym) or self.symbols.get(sym) or collection.CATALOG_SPECS.get(sym)
        if not spec or not spec.get("session"):
            return []
        missing = open_mask(grid, spec["session"]) & ~grid.isin(w["time"])
        if not missing.any():
            return []
        m = missing.astype(np.int8)
        e = np.diff(np.concatenate([[0], m, [0]]))
        starts, ends = np.flatnonzero(e == 1), np.flatnonzero(e == -1)
        base = int(grid[0].timestamp())
        return [(base + 60 * int(a), base + 60 * int(b)) for a, b in zip(starts, ends)
                if b - a >= self.cfg.gap_min_minutes]

    def _refresh_symbol(self, src: str, sym: str, now: float):
        ss = self._sym(src, sym)
        w = self._win_get(src, sym)
        if len(w):
            ss["last_bar"] = w["time"].max().isoformat()
            ss["last_bar_backfill"] = bool(w.loc[w["time"].idxmax(), "backfill"])
        old = ss.get("gaps") or {}
        se = ss.get("source_empty") or []
        gaps = {}
        for a, b in self._gap_runs(src, sym, now):
            g = old.get(str(a), {})
            empty = any(x <= a and b <= y for x, y in se)
            asked = int(g.get("asked", 0))
            status = "source_empty" if empty else ("given_up" if asked >= ASK_GIVE_UP else "open")
            gaps[str(a)] = {"start": _iso(a), "end": _iso(b), "minutes": (b - a) // 60, "status": status, "asked": asked,
                            "_a": a, "_b": b}
        ss["gaps"] = gaps
        # 今日（紐約 17:00 日界的交易日）
        d0, d1 = trading_day_bounds(pd.Series([pd.Timestamp(now, unit="s", tz="UTC")]))
        a, b = d0.iloc[0], d1.iloc[0]
        today = w[(w["time"] >= a) & (w["time"] < b)] if len(w) else w
        lv = today[~today["backfill"]] if len(today) else today
        sc = lv["spread_close"].dropna() if len(lv) else pd.Series(dtype=float)
        tg = [g for g in gaps.values() if g["_b"] > a.timestamp()]
        ss["today"] = {
            "day_open": a.isoformat(), "day_close": b.isoformat(),
            "bars": int(len(today)), "live": int(len(lv)), "backfill": int(len(today) - len(lv)),
            "spread_close_median": float(sc.median()) if len(sc) else None,
            "spread_close_max": float(sc.max()) if len(sc) else None,
            "spread_close_p95": float(sc.quantile(0.95)) if len(sc) else None,
            "spread_n": int(len(sc)),
            "gaps": [{k: v for k, v in g.items() if not k.startswith("_")} for g in tg],
            "gap_open": sum(1 for g in tg if g["status"] == "open"),
            "gap_open_minutes": sum(g["minutes"] for g in tg if g["status"] == "open"),
            "gap_source_empty_minutes": sum(g["minutes"] for g in tg if g["status"] == "source_empty"),
        }

    def _need_from(self, src: str, sym: str, now: float, packet_off: int | None, *, days: int,
                   include_tail: bool) -> int:
        """要 EA 從哪根（服務器時間）開始發。0 = 沒有記錄，按 EA 自己的回補上限。
        include_tail：hello 時連「最後一根之後」也要（斷線期間）；平時只要缺口。"""
        ss = self._sym(src, sym)
        h = self._hist(src)
        off = h.current if h.current is not None else packet_off
        w = self._win_get(src, sym)
        if off is None:
            return 0
        if not len(w):
            return 0
        self._refresh_symbol(src, sym, now)
        lo = now - days * 86400
        opens = [g for g in ss["gaps"].values() if g["status"] == "open" and g["_a"] >= lo]
        target = None
        if opens:
            g = min(opens, key=lambda x: x["_a"])
            target = g["_a"]
            asked_at = ss.setdefault("asked_at", {})
            for x in opens:                       # 同一缺口一分鐘內重複索要只算一次
                k = str(x["_a"])
                if now - asked_at.get(k, 0) >= 60:
                    x["asked"] += 1
                    asked_at[k] = now
            ss["asked_at"] = {k: v for k, v in asked_at.items() if v > now - 2 * 86400}
        elif include_tail:
            target = int(w["time"].max().timestamp()) + 60
        if target is None:
            return 0
        # 目標之後時差換過：多要一小時，保證不漏（多發的由去重吃掉）
        margin = 3600 if any(s["from"] > target for s in h.segments[1:]) else 0
        return int(target + off - margin)

    def _continuity(self, src: str, sym: str, df: pd.DataFrame):
        """新根與前一根（5 分鐘內）的跳空：收盤 → 開盤相差超過 jump_pct% 記一筆。"""
        w = self._win_get(src, sym)
        if not len(w):
            return
        ss = self._sym(src, sym)
        t = df["time"].min()
        prev = w[w["time"] < t]
        if not len(prev):
            return
        p = prev.iloc[-1]
        if t - p["time"] > pd.Timedelta(minutes=5):
            return
        o = float(df.loc[df["time"] == t, "bid_open"].iloc[0])
        jump = abs(o - float(p["bid_close"])) / float(p["bid_close"]) * 100
        if jump > self.cfg.jump_pct:
            ss["jumps"]["count"] += 1
            ss["jumps"]["recent"] = ([{"at": t.isoformat(), "pct": round(jump, 3)}] + ss["jumps"]["recent"])[:10]

    # ── 週期性工作 ───────────────────────────────────────
    def periodic(self):
        """合併舊分片、對照歷史檔案、寫狀態。由 httpd 的後台線程每隔幾秒調一次。"""
        with self.lock:
            self._active_collection()
            now = self.now()
            today = pd.Timestamp(now, unit="s", tz="UTC").strftime("%Y-%m-%d")
            for src, s in self.state["sources"].items():
                for sym in list(s.get("symbols") or {}):
                    try:
                        self.store.compact(src, sym, today)
                    except (OSError, ValueError) as e:
                        self._log(f"合併分片失敗 {src}/{sym}：{e}")
                    if self.cfg.history_check and self.hist_data_dir is not None:
                        self._history_check(src, sym, now)
        self.write_state(force=True)

    def _history_check(self, src: str, sym: str, now: float):
        """實時根與歷史檔案（data/m1）同一分鐘的中間價相差多少；若錯開一小時反而更接近，提示時間可能錯了。
        只給統計數字，不輸出任何行情。"""
        ss = self._sym(src, sym)
        w = self._win_get(src, sym)
        lv = w[~w["backfill"]] if len(w) else w
        if len(lv) < 30:
            return
        hist = self._hist_frame(sym, sorted(set(lv["time"].dt.year)))
        if hist is None or hist.empty:
            ss["history_check"] = {"at": _iso(now), "compared": 0, "note": "歷史檔案裡沒有同一時段的數據"}
            return
        mid_l = ((lv["bid_close"] + lv["ask_close"]) / 2).to_numpy()
        hs = hist.set_index("time")["mid"]
        _, specs, _, _ = self._active_collection()
        spec = specs.get(sym) or self.symbols.get(sym) or collection.CATALOG_SPECS.get(sym)
        if not spec or not spec.get("pip_size"):
            return
        pip = float(spec["pip_size"])
        res = {}
        for shift in (-60, 0, 60):
            idx = lv["time"] + pd.Timedelta(minutes=shift)
            m = hs.reindex(idx).to_numpy()
            ok = ~np.isnan(m)
            res[shift] = (int(ok.sum()), float(np.median(np.abs(mid_l[ok] - m[ok]))) / pip if ok.any() else None)
        n0, d0 = res[0]
        best = min((s for s in res if res[s][1] is not None), key=lambda s: res[s][1], default=0)
        suspect = bool(n0 >= 30 and d0 is not None and best != 0 and res[best][1] < d0 / 3)
        ss["history_check"] = {"at": _iso(now), "compared": n0, "median_diff_pips": d0,
                               "best_shift_min": best, "suspect_shift": suspect,
                               "by_shift": {str(k): v[1] for k, v in res.items()}}

    def _hist_frame(self, sym: str, years: list[int]):
        parts = []
        for y in years:
            f = self.hist_data_dir / "m1" / sym / f"{y}.parquet"
            if not f.exists():
                continue
            key = (sym, y)
            mt = f.stat().st_mtime
            hit = self._hist_cache.get(key)
            if not hit or hit[0] != mt:
                d = pd.read_parquet(f, columns=["time", "bid_close", "ask_close"])
                d = pd.DataFrame({"time": pd.to_datetime(d["time"], utc=True),
                                  "mid": (d["bid_close"] + d["ask_close"]) / 2})
                self._hist_cache[key] = hit = (mt, d)
            parts.append(hit[1])
        return pd.concat(parts, ignore_index=True) if parts else None

    def close(self):
        self.write_state(force=True, running=False)


def _merge_ranges(rs: list, keep_after: float) -> list:
    rs = sorted([list(x) for x in rs if x[1] > keep_after])
    out = []
    for a, b in rs:
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out[-200:]
