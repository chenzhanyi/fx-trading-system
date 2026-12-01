"""影子 lane 的目標持倉單輸出口（P1：只記不送）。

位置：``<根>/<管道>/targets.jsonl``，每行一份規範 JSON，只追加。根目錄的取法見 ``targets_root``；
與影子賬本目錄（data/shadow）分開，賬本的檔案、內容、清單一概不碰。

什麼時候記一份：
- 已提交的影子狀態處理過新的判定根（n_decisions 變了）⟹ 每根判定 K 線一份（第五節：每根判定根
  收盤後發布完整目標，網關靠它判斷時效）；一輪提交跨過多根判定根（例如停機後補跑）時只記最後狀態，
  中間各根已被取代，目標狀態語義下不需要補；
- 判定根之間意圖變了（掛單成交、止損止盈觸發、待成交指令兌現）⟹ 也記一份；
- 其他（只有影子淨值浮動）不記。seq 只在真的記下一份時加一。

崩潰安全：
- 只由「已提交」的影子狀態推導（runner 在賬本 commit 之後才調用），不會為未提交的狀態記目標；
- commit 之後、記目標之前崩潰 ⟹ 重啟時 Pipeline 建好就補記一份（與檔案最後一份比對，相同就不記）；
- 寫入是單次 append + fsync；檔尾若有半行（寫到一半崩潰）先截掉這半行再續寫，seq 從最後一份完整記錄接續。
"""
from __future__ import annotations

import os
from pathlib import Path

import pandas as pd

from ..data import config as data_config
from ..data.resample import TIMEFRAMES, bucket_bounds
from .target_book import decode_book, derive_native, encode_book

FILE_NAME = "targets.jsonl"
M1_STEP = pd.Timedelta(minutes=1)
TAIL_WINDOW = pd.Timedelta(days=21)
TAIL_BYTES = 1 << 20


def targets_root(shadow_root: Path, settings: dict | None = None) -> Path:
    """FX_LIVE_TARGETS_DIR > settings.live_targets.directory > 影子賬本根目錄旁的 live_targets/。

    默認跟着影子根走（data/shadow ⟹ data/live_targets），所以把影子根指到臨時目錄的運行
    不會寫進倉庫真的 data/live_targets。
    """
    env = os.environ.get("FX_LIVE_TARGETS_DIR")
    if env:
        return Path(env)
    configured = ((settings or {}).get("live_targets") or {}).get("directory")
    if configured:
        return data_config.ROOT / configured
    return Path(shadow_root).parent / "live_targets"


def decision_bars(times: pd.Series, timeframe: str, start, end):
    """(最近一根判定 K 線的收盤時刻, 下一根判定 K 線的名義收盤時刻)；沒有判定根則 (None, None)。

    與引擎同一口徑：判定根 = 有 M1 落入、open_time ≥ start、close_time ≤ end 的週期 K 線（close_time 是
    名義收盤，只取決於時刻本身，所以只看末尾一段 M1 就與全段合成相同）。
    """
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    times = pd.Series(pd.to_datetime(times, utc=True)).reset_index(drop=True)
    times = times[times >= start]
    if times.empty:
        return None, None
    if timeframe == "M1":
        last = times[times + M1_STEP <= end]
        if last.empty:
            return None, None
        close = last.iloc[-1] + M1_STEP
        return close, close + M1_STEP
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"未知判定週期 {timeframe}")
    for window in (times[times >= end - TAIL_WINDOW], times):
        if window.empty:
            continue
        o, c = bucket_bounds(window.reset_index(drop=True), timeframe)
        ok = (o >= start) & (c <= end)
        if ok.any():
            close = c[ok].max()
            nxt = bucket_bounds(pd.Series([close]), timeframe)[1].iloc[0]
            return close, nxt
    return None, None


class PipelineCollision(ValueError):
    """影子管道與 fx-next 管道同名（共用 live_targets 命名空間）：拒絕寫入。"""


def _check_owner(pipeline: str, last: dict | None, engine: str):
    """同一個 targets.jsonl 只能由一種引擎寫（我方影子 native／fx-next lane fx_next）。"""
    if last is not None and last.get("engine") != engine:
        raise PipelineCollision(
            f"管道代號 {pipeline} 撞名：{FILE_NAME} 已由 {last.get('engine')} 寫入，這次是 {engine}；"
            f"影子管道與 fx-next 管道共用目標單目錄，須改用不同代號")


class TargetRecorder:
    """每條管道一個 targets.jsonl。調用方負責吞掉異常（目標是次要輸出，不能影響影子）。"""

    def __init__(self, root: Path, *, clock=None):
        self.root = Path(root)
        self.clock = clock or (lambda: pd.Timestamp.now(tz="UTC"))
        self._last: dict[str, dict | None] = {}

    def path(self, pipeline: str) -> Path:
        return self.root / pipeline / FILE_NAME

    def last(self, pipeline: str) -> dict | None:
        """最後一份完整記錄（已校驗）；檔尾半行會被截掉。"""
        if pipeline not in self._last:
            self._last[pipeline] = self._load_last(self.path(pipeline))
        return self._last[pipeline]

    @staticmethod
    def _load_last(path: Path) -> dict | None:
        if not path.exists():
            return None
        with path.open("r+b") as stream:
            size = stream.seek(0, os.SEEK_END)
            if size == 0:
                return None
            offset = max(0, size - TAIL_BYTES)
            stream.seek(offset)
            data = stream.read()
            if not data.endswith(b"\n"):
                cut = data.rfind(b"\n")
                keep = offset + cut + 1 if cut >= 0 else offset
                if cut < 0 and offset > 0:
                    raise ValueError(f"{path} 檔尾超過 {TAIL_BYTES} 位元組沒有換行，拒絕自動截斷")
                stream.truncate(keep)
                stream.flush()
                os.fsync(stream.fileno())
                data = data[:cut + 1] if cut >= 0 else b""
            lines = data.splitlines()
            if not lines:
                return None
            return decode_book(lines[-1].decode("utf-8"))

    def record(self, config: dict, status: dict, market: pd.DataFrame):
        """由已提交的影子狀態記一份目標（需要時）。返回記下的目標或 None。"""
        execution = status.get("execution")
        if not isinstance(execution, dict) or market is None or market.empty:
            return None
        n_decisions = execution.get("n_decisions", 0)
        if not n_decisions:
            return None
        times = market["time"]
        end = pd.Timestamp(times.iloc[-1]) + M1_STEP
        as_of_bar, valid_until = decision_bars(times, config["timeframe"], config["start"], end)
        if as_of_bar is None:
            raise ValueError("影子已有判定但在行情中找不到判定根")
        pipeline = config["id"]
        last = self.last(pipeline)
        _check_owner(pipeline, last, "native")
        if last is not None and pd.Timestamp(as_of_bar) < pd.Timestamp(last["as_of_bar"]):
            raise ValueError(f"{pipeline} 的判定根 {pd.Timestamp(as_of_bar).isoformat()} 早於上一份"
                             f"（{last['as_of_bar']}），拒絕倒退")
        seq = 1 if last is None else last["seq"] + 1
        book = derive_native(execution, config, seq=seq, as_of_bar=as_of_bar, valid_until=valid_until,
                             recorded_at=self.clock(), shadow_as_of=status.get("as_of"))
        if (last is not None and last["shadow"] is not None
                and last["shadow"]["n_decisions"] == book["shadow"]["n_decisions"]
                and last["intent_sha256"] == book["intent_sha256"]):
            return None
        line = encode_book(book)
        try:
            self._append(pipeline, line)
        except BaseException:
            self._last.pop(pipeline, None)            # 下次重讀檔尾（截掉可能寫了一半的行）再接續 seq
            raise
        self._last[pipeline] = book
        return book

    def append_book(self, book: dict) -> dict:
        """記一份已組好的目標（fx-next lane 用）：校驗、seq 必須緊接上一份、判定根必須晚於上一份。"""
        pipeline = book["pipeline"]
        line = encode_book(book)
        last = self.last(pipeline)
        _check_owner(pipeline, last, book["engine"])
        expected = 1 if last is None else last["seq"] + 1
        if book["seq"] != expected:
            raise ValueError(f"{pipeline} 的 seq 應為 {expected}，收到 {book['seq']}")
        if last is not None and pd.Timestamp(book["as_of_bar"]) <= pd.Timestamp(last["as_of_bar"]):
            raise ValueError(f"{pipeline} 的判定根必須晚於上一份（{last['as_of_bar']}）")
        try:
            self._append(pipeline, line)
        except BaseException:
            self._last.pop(pipeline, None)
            raise
        self._last[pipeline] = book
        return book

    def _append(self, pipeline: str, line: str):
        path = self.path(pipeline)
        if not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        payload = (line + "\n").encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            written = os.write(fd, payload)
            if written != len(payload):
                raise OSError(f"目標持倉單只寫入 {written}/{len(payload)} 位元組")
            os.fsync(fd)
        finally:
            os.close(fd)
