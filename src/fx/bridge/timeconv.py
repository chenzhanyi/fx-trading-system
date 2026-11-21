"""券商服務器時間 → UTC。

- 時差 = 服務器時間 − GMT。EA 每根實時 K 線收盤時量一次（`off`），每個包頭也帶一組時間。
  原值按 15 分鐘取整；取整後殘差超過 OFFSET_RESIDUAL_MAX 的（TimeCurrent 停住、電腦時鐘不準）不當觀測。
- 時差歷史：實時根的觀測連成若干段（同一時差的一段 [from, to]，UTC 秒）。換了時差要連續觀測到
  CONFIRM_N 根才算真的換了（防單根異常）。
- 補發根只有服務器時間 t。對每個候選時差 o 算 u = t − o，再問「歷史認為 u 時刻的時差是多少」，
  恰好一個候選自洽才算能換算；否則標「時間不確定」，不寫進正式數據。
  「歷史認為的時差」：u 落在某段內就是那段的；落在兩段之間或歷史之外，只有在 u 與相鄰觀測之間
  沒有任何夏令時切換日（默認看紐約和倫敦兩個時區）時才沿用相鄰段的時差；兩側時差不同一律判不了。
"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

OFFSET_GRID = 900
OFFSET_RESIDUAL_MAX = 120
OFFSET_ABS_MAX = 14 * 3600
CONFIRM_N = 3
DEFAULT_DST_ZONES = ("America/New_York", "Europe/London")
LONG_SPAN = 150 * 86400          # 兩點相隔這麼久，按「中間可能有一對切換」處理


def round_offset(raw: int) -> tuple[int | None, int]:
    """原值 → (取整後的時差秒數或 None, 殘差)。"""
    r = int(round(raw / OFFSET_GRID)) * OFFSET_GRID
    resid = raw - r
    if abs(resid) > OFFSET_RESIDUAL_MAX or abs(r) > OFFSET_ABS_MAX:
        return None, resid
    return r, resid


def fmt_offset(off: int | None) -> str:
    if off is None:
        return "未知"
    sign = "+" if off >= 0 else "−"
    h, m = divmod(abs(off) // 60, 60)
    return f"UTC{sign}{h}" + (f":{m:02d}" if m else "")


@lru_cache(maxsize=4096)
def _utcoff(zone: str, hour_epoch: int) -> int:
    dt = datetime.fromtimestamp(hour_epoch, timezone.utc).astimezone(ZoneInfo(zone))
    return int(dt.utcoffset().total_seconds())


def dst_change_between(a: int, b: int, zones=DEFAULT_DST_ZONES) -> bool:
    """[a, b]（UTC 秒）之間是否可能有夏令時切換。"""
    if a > b:
        a, b = b, a
    if b - a > LONG_SPAN:
        return True
    ha, hb = a - a % 3600, b - b % 3600 + 3600
    return any(_utcoff(z, ha) != _utcoff(z, hb) for z in zones)


class OffsetHistory:
    """實時段觀測到的時差歷史。segments：[{"off", "from", "to"}]（UTC 秒，按時間排序）。"""

    def __init__(self, segments=None, pending=None, zones=DEFAULT_DST_ZONES):
        self.segments = [dict(s) for s in (segments or [])]
        self.pending = dict(pending) if pending else None
        self.zones = tuple(zones)

    def to_dict(self) -> dict:
        return {"segments": self.segments, "pending": self.pending}

    @property
    def current(self) -> int | None:
        return self.segments[-1]["off"] if self.segments else None

    def observe(self, off: int, at: int) -> str | None:
        """記一次可靠觀測（時差 off、UTC 時刻 at）。返回 "changed" 表示確認換了時差。"""
        segs = self.segments
        if not segs:
            segs.append({"off": off, "from": at, "to": at})
            return "first"
        last = segs[-1]
        if at < last["from"]:              # 遲到的舊觀測：只在落在某段內且一致時才不管
            return None
        if off == last["off"]:
            last["to"] = max(last["to"], at)
            self.pending = None
            return None
        # 時差不同的觀測必須晚於當前段的末端：落在段內的遲到觀測（跨包/跨品種亂序）
        # 若計入，會追加與舊段重疊的新段並讓 current 倒退（2026-11-22 審計 A3）。
        if at <= last["to"]:
            return None
        p = self.pending
        if p and p["off"] == off:
            if at <= p["to"]:              # 重複或亂序的時刻不重複計數：確認要 CONFIRM_N 個不同且遞增的時刻
                return None
            p["n"] += 1
            p["to"] = at
        else:
            p = self.pending = {"off": off, "from": at, "to": at, "n": 1}
        if p["n"] >= CONFIRM_N:
            if p["from"] <= last["to"]:    # 防禦：新段絕不與舊段重疊
                self.pending = None
                return None
            segs.append({"off": off, "from": p["from"], "to": p["to"]})
            self.pending = None
            return "changed"
        return None

    def implied(self, u: int, extra=()) -> int | None:
        """歷史認為 UTC 時刻 u 的時差；判不了返回 None。extra：額外的單點觀測 (off, at)。"""
        anchors = [(s["from"], s["to"], s["off"]) for s in self.segments]
        anchors += [(at, at, off) for off, at in extra]
        anchors.sort()
        prev = nxt = None
        for a, b, off in anchors:
            if a - 60 <= u <= b:
                return off
            if b < u:
                prev = (a, b, off)
            elif a > u and nxt is None:
                nxt = (a, b, off)
        if prev and nxt:
            if prev[2] != nxt[2] or dst_change_between(prev[1], nxt[0], self.zones):
                return None
            return prev[2]
        if prev:
            return None if dst_change_between(prev[1], u, self.zones) else prev[2]
        if nxt:
            return None if dst_change_between(u, nxt[0], self.zones) else nxt[2]
        return None

    def resolve(self, t_server: int, extra=()) -> tuple[int | None, int | None]:
        """補發根的服務器時間 → (UTC 秒, 所用時差)；換算不了返回 (None, None)。"""
        cands = {s["off"] for s in self.segments} | {off for off, _ in extra}
        ok = [o for o in sorted(cands) if self.implied(t_server - o, extra) == o]
        if len(ok) != 1:
            return None, None
        return t_server - ok[0], ok[0]
