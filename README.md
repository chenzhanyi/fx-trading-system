# 外匯交易系統

目前只有數據層（階段一）。規劃見 `規劃文檔.md`。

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
.venv/bin/python -m pytest               # 測試（不連網、不讀真實數據）
```

各命令可加 `--symbols EURUSD XAUUSD` 只處理部分品種。品種規格在 `config/symbols.yaml`，路徑與參數在 `config/settings.yaml`。

## 數據說明

- M1：`data/m1/<SYMBOL>/<年>.parquet`，時間為 K 線開盤時刻（UTC）。欄位 `time`、`bid_*`、`ask_*`（open/high/low/close）、`volume`、`source`。
- `source`：`archive` = 舊倉庫歷史包（第三方，2015–2023，已剔除休市填平行）；`oanda` = OANDA v20（2024 起，只收已收盤 K 線）。
- **volume 含義不同**：歷史包是成交量（帶小數），OANDA 是報價次數（整數），不可跨來源比較。
- 派生週期：`data/derived/<TF>/<SYMBOL>/<年>.parquet`，可由 M1 完全重建。M5/M15/H1 按 UTC 對齊；H4/D1 以紐約 17:00 為日界（含夏令時）。`close_time` 為名義收盤時刻；跨來源的 K 線 `source` 為 `mixed`。
- 合成函數：`fx.data.resample.resample(m1_df, timeframe)`。
