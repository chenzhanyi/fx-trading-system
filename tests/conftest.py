from pathlib import Path
import copy

import numpy as np
import pandas as pd
import pytest


@pytest.fixture(autouse=True)
def _screen_v2_paths_and_routing_are_isolated(monkeypatch, tmp_path):
    """Keep default tests on legacy routing and send all default v2 state to tmp_path."""
    import yaml
    from fx.data import config as data_config
    from fx.screen import v2_rules

    source = yaml.safe_load((data_config.CONFIG_DIR / "screen_v2.yaml").read_text(encoding="utf-8"))
    isolated_rules = copy.deepcopy(source)
    isolated_rules["enabled"] = False
    rules_path = tmp_path / "screen_v2.yaml"
    rules_path.write_text(yaml.safe_dump(isolated_rules, allow_unicode=True, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(v2_rules, "DEFAULT_CONFIG", rules_path)

    real_settings = data_config.settings
    screen_state = tmp_path / "screen_v2"

    def isolated_settings():
        settings = real_settings()
        v2 = settings.setdefault("screen_v2", {})
        v2["family_ledger"] = str(screen_state / "family-lineage.sqlite3")
        v2["cohort_dir"] = str(screen_state / "cohorts")
        v2["second_round_audit"] = str(screen_state / "second-round-audit.jsonl")
        return settings

    monkeypatch.setattr(data_config, "settings", isolated_settings)

# 合成數據測試專用的分段：合成 M1 的日期落在 2024 年，與真實保留段重疊；這些測試驗的是成交與閘口，
# 不是保留段，所以顯式把保留段挪到遠未來。保留段守衛本身另有測試（test_holdout_guard.py）。
SYNTH_SEGMENTS = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
                  "holdout": ["2100-01-01", None]}


@pytest.fixture(autouse=True)
def _never_touch_real_holdout_log(monkeypatch, tmp_path_factory):
    """任何測試都不許寫入庫的真 holdout_usage.log、validation_usage.log：進程內一律改指臨時文件。"""
    from fx.data import config
    real = config.path
    tmp = tmp_path_factory.mktemp("usage_logs")
    fakes = {"holdout_log": tmp / "holdout_usage.log", "validation_log": tmp / "validation_usage.log"}
    monkeypatch.setattr(config, "path", lambda k: fakes[k] if k in fakes else real(k))


@pytest.fixture(autouse=True)
def _remote_timeout_telemetry_is_temporary(monkeypatch, tmp_path):
    """Remote backtest tests write calibration records only under pytest's temporary directory."""
    from fx import remote_timeout
    monkeypatch.setattr(remote_timeout, "telemetry_path", lambda _root: tmp_path / "remote-timeouts.jsonl")


@pytest.fixture(autouse=True)
def _never_run_genflow_on_real_strategies(monkeypatch):
    """策略生成隊列一建起來就會把真 strategies/ 下「運行中」的任務標成中斷：測試裡一律不許指向它。"""
    from fx.data import config
    from fx.genflow import flow as gf
    real_root = (config.ROOT / "strategies").resolve()
    orig = gf.Flow.__init__

    def guarded(self, strategies_dir, *a, **kw):
        if Path(strategies_dir).resolve() == real_root:
            raise AssertionError("測試不許在倉庫真的 strategies/ 上建策略生成隊列（請傳臨時目錄）")
        orig(self, strategies_dir, *a, **kw)
    monkeypatch.setattr(gf.Flow, "__init__", guarded)


@pytest.fixture(autouse=True)
def _no_live_mac_free_memory(monkeypatch):
    """算力池讀本機實際可用記憶體會讓結果隨機器忙閒浮動：測試裡一律當作「沒有這個讀數」（只看靜態預算）；
    要測這一項的測試自行注入數字。"""
    from fx import compute_pool
    monkeypatch.setattr(compute_pool, "local_available_mib", lambda: None)


@pytest.fixture(autouse=True)
def _never_touch_real_bridge_state(monkeypatch, tmp_path_factory):
    """接收端的狀態文件、實時數據目錄、令牌：測試裡一律指向臨時位置，不讀真的 .cache/bridge、data/live、FX_BRIDGE_TOKEN。"""
    tmp = tmp_path_factory.mktemp("bridge_env")
    monkeypatch.setenv("FX_BRIDGE_STATE", str(tmp / "status.json"))
    monkeypatch.setenv("FX_LIVE_DIR", str(tmp / "live"))
    monkeypatch.delenv("FX_BRIDGE_TOKEN", raising=False)


@pytest.fixture(autouse=True)
def _never_touch_real_master_bars(monkeypatch, tmp_path_factory):
    """主 K 線：影子／fx-next 的讀者可能順手推進主 K 線；測試裡一律寫臨時目錄，不寫倉庫的 data/master。"""
    monkeypatch.setenv("FX_MASTER_DIR", str(tmp_path_factory.mktemp("master")))


@pytest.fixture(autouse=True)
def _never_touch_real_live_targets(monkeypatch, tmp_path_factory):
    """目標持倉單（實盤並軌 P1）：測試裡一律寫臨時目錄，不寫倉庫的 data/live_targets。"""
    monkeypatch.setenv("FX_LIVE_TARGETS_DIR", str(tmp_path_factory.mktemp("live_targets")))


@pytest.fixture(autouse=True)
def _never_touch_real_fxnext_lane(monkeypatch, tmp_path_factory):
    """fx-next 實盤 lane（實盤並軌 P2）：狀態目錄一律臨時，不寫倉庫的 data/live_fxnext。"""
    monkeypatch.setenv("FX_FXNEXT_LIVE_DIR", str(tmp_path_factory.mktemp("live_fxnext")))
    monkeypatch.delenv("FX_FXNEXT_CRASH_AT", raising=False)


@pytest.fixture(autouse=True)
def _never_touch_real_live_gateway(monkeypatch, tmp_path_factory):
    """下單網關（實盤並軌 P3）：帳本、狀態檔一律臨時目錄，不寫倉庫的 data/live_gateway。"""
    monkeypatch.setenv("FX_LIVE_GATEWAY_DIR", str(tmp_path_factory.mktemp("live_gateway")))


@pytest.fixture
def historical_class_a_screening(monkeypatch):
    """2026-12-08 起任何入口都不再篩 A 類（待轉調參）。舊 A 類篩選機制仍保留作歷史記錄的讀寫，
    這些測試要照舊驗它，就顯式關掉入口的 A 類攔截；攔截本身由 test_tunable_migration 驗。"""
    from fx.screen import tune_gate
    monkeypatch.setattr(tune_gate, "class_a_reason", lambda *_a, **_k: None)


def make_m1(times, mids=None, spread=0.0002, volume=1.0, source="archive"):
    """由時間與中間價造 M1；每根 high=mid+0.0005、low=mid-0.0005。"""
    t = pd.DatetimeIndex(pd.to_datetime(times, utc=True))
    mids = np.arange(len(t), dtype=float) * 0.0001 + 1.1 if mids is None else np.asarray(mids, float)
    half = spread / 2
    df = pd.DataFrame({"time": t})
    for side, sgn in (("bid", -1), ("ask", 1)):
        df[f"{side}_open"] = mids + sgn * half
        df[f"{side}_high"] = mids + 0.0005 + sgn * half
        df[f"{side}_low"] = mids - 0.0005 + sgn * half
        df[f"{side}_close"] = mids + 0.0001 + sgn * half
    df["volume"] = float(volume)
    df["source"] = source
    return df


@pytest.fixture
def m1_factory():
    return make_m1


def random_walk_m1(start="2024-03-04", days=12, seed=0, gap_frac=0.05, spread_pips=(0.5, 3.0)):
    """合成隨機遊走 M1：含週末休市、隨機缺分鐘、變動點差；高低價隨機。"""
    rng = np.random.default_rng(seed)
    t = pd.date_range(start, periods=days * 1440, freq="1min", tz="UTC")
    ny = t.tz_convert("America/New_York")
    wk = ny.day_of_week * 1440 + ny.hour * 60 + ny.minute
    t = t[~((wk >= 4 * 1440 + 17 * 60) & (wk < 6 * 1440 + 17 * 60))]
    t = t[rng.random(len(t)) > gap_frac]
    n = len(t)
    o = 1.1 + np.cumsum(rng.normal(0, 0.00015, n))
    c = o + rng.normal(0, 0.0001, n)
    h = np.maximum(o, c) + rng.exponential(0.00008, n)
    lo = np.minimum(o, c) - rng.exponential(0.00008, n)
    spr = rng.uniform(*spread_pips, n) * 0.0001
    df = pd.DataFrame({"time": t})
    for f, v in (("open", o), ("high", h), ("low", lo), ("close", c)):
        df[f"bid_{f}"] = v
        df[f"ask_{f}"] = v + spr
    df["volume"] = rng.integers(1, 50, n).astype(float)
    df["source"] = "archive"
    return df


SPEC = {"pip_size": 0.0001, "contract_size": 100000, "min_lot": 0.01, "lot_step": 0.01,
        "quote_currency": "USD"}
