# 外匯交易系統

目前有數據層（階段一）與回測引擎（階段二）。規劃見 `規劃文檔.md`。

## 安裝

```sh
python3 -m venv .venv            # 需 Python ≥ 3.10
.venv/bin/pip install -r requirements.txt -e .
echo 'OANDA_API_KEY=...' > .env   # 或設環境變量；.env 不入庫
```

## 使用

```sh
.venv/bin/python -m fx import-archive    # 從歷史包 zip 導入 2015–2023 M1
.venv/bin/python -m fx fetch-oanda       # 用 OANDA 補 2024-01-01 至今（續傳、可重跑）
.venv/bin/python -m fx build-derived     # 合成 M5/M15/H1/H4/D1 緩存
.venv/bin/python -m fx quality-report    # 生成 reports/data_quality.md 與 .json
.venv/bin/python -m fx backtest --segment tune          # 示例策略、EURUSD、M15、調參段
.venv/bin/python -m pytest               # 測試（不連網、不讀真實數據）
.venv/bin/python -m pytest -m slow       # 另跑讀真實數據的慢測試（EURUSD 2019 截斷測試）
```

各命令可加 `--symbols EURUSD XAUUSD` 只處理部分品種。品種規格在 `config/symbols.yaml`，路徑與參數在 `config/settings.yaml`。

## 數據說明

- M1：`data/m1/<SYMBOL>/<年>.parquet`，時間為 K 線開盤時刻（UTC）。欄位 `time`、`bid_*`、`ask_*`（open/high/low/close）、`volume`、`source`。
- `source`：`archive` = 舊倉庫歷史包（第三方，2015–2023，已剔除休市填平行）；`oanda` = OANDA v20（2024 起，只收已收盤 K 線）。
- **volume 含義不同**：歷史包是成交量（帶小數），OANDA 是報價次數（整數），不可跨來源比較。
- 派生週期：`data/derived/<TF>/<SYMBOL>/<年>.parquet`，可由 M1 完全重建。M5/M15/H1 按 UTC 對齊；H4/D1 以紐約 17:00 為日界（含夏令時）。`close_time` 為名義收盤時刻；跨來源的 K 線 `source` 為 `mixed`。
- 合成函數：`fx.data.resample.resample(m1_df, timeframe)`。

## 回測

- 代碼：`src/fx/backtest/`。`gate.py` 時鐘閘口（策略唯一的取數入口）；`engine.py` 成交模擬；`strategy.py` 策略協議與指令；`costs.py` 成本模型與手數；`ledger.py` 賬本輸出；`segments.py` 保留段守衛；`truncation.py` 通用截斷測試。示例策略在 `src/fx/strategies/ma_cross.py`。
- 策略協議：`on_bar(ctx)` 返回 `None` 或 `Open(方向, stop, target=None, indicators={})` / `Modify(stop=, target=)` / `Close(reason)`。`ctx.bars(tf, n)` 只給已收盤的 K 線副本；指標在切片上現算。
- 命令行：`python -m fx backtest [--segment tune|validate | --start --end] [--strategy ma_cross] [--symbol EURUSD] [--tf M15] [--cost data|fixed --spread 點] [--slippage 點] [--lots 手 | --risk 百分比] [--param 名=值]`。默認值在 `config/settings.yaml` 的 `backtest:`。
- 輸出：`runs/<run_id>/`（不入庫）下 `trades.json`、`rejects.json`、`params.json`、`summary.json`。
- 保留段（2024 起）：區間與之重疊時默認拒絕；加 `--holdout` 才放行，並追加記錄到 `holdout_usage.log`（入庫）。
- 成交規則與時刻約定見 `engine.py` 開頭註釋。
