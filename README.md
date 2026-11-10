# 外匯交易系統

目前有數據層（階段一）、回測引擎（階段二）與分析平台（階段四）。規劃見 `規劃文檔.md`。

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
.venv/bin/python -m fx serve             # 分析平台：http://127.0.0.1:8801/（--port 換端口）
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
- 命令行：`python -m fx backtest [--segment tune|validate | --start --end] [--strategy ma_cross] [--symbol EURUSD] [--tf M15] [--cost data|fixed --spread 點] [--slippage 點] [--lots 手 | --risk 百分比] [--param 名=值] [--tag 標記]`。`--tag` 附加在 run_id 末尾（分析平台重跑時用來避免同秒重名）。默認值在 `config/settings.yaml` 的 `backtest:`。
- 輸出：`runs/<run_id>/`（不入庫）下 `trades.json`、`rejects.json`、`params.json`、`summary.json`。
- 保留段（2024 起）：區間與之重疊時默認拒絕；加 `--holdout` 才放行，並追加記錄到 `holdout_usage.log`（入庫）。
- 成交規則與時刻約定見 `engine.py` 開頭註釋。
- 路徑覆蓋：環境變量 `FX_DATA_DIR`、`FX_RUNS_DIR`、`FX_HOLDOUT_LOG`（一般為 `FX_<settings 鍵名大寫>`）優先於 `config/settings.yaml`。測試和分析平台的重跑用它把數據根、結果目錄指到別處。

## 分析平台

```sh
.venv/bin/python -m fx serve             # 只綁 127.0.0.1，默認端口 8801；Ctrl+C 停止
.venv/bin/python -m fx serve --port 8811
```

瀏覽器打開 `http://127.0.0.1:8801/`。不需要聯網。

- **回測列表**：`runs/` 下每次回測一行，可排序；勾選 2–4 次進對比。保留段回測照常列出，但整行標紅並帶「保留段」標記。
- **單次回測**：三個分頁。
  - K 線複盤：點成交表某一行，圖跳到那筆；入場箭頭（藍＝多、橙＝空）、出場圓點（綠＝盈、紅＝虧），止損止盈虛線只畫在持倉期間，中途改單畫成階梯；右側列出這筆的全部欄位。上一筆／下一筆按鈕或鍵盤左右鍵，順序跟成交表當前的排序和篩選走。週期可切 M1–D1（默認回測的判定週期），價格可切買價／賣價／中間價；拖動到邊緣自動續載。可疊加 SMA / EMA，在當前顯示的 K 線上計算；策略若聲明了默認疊加（如均線交叉的快慢線，按中間價算，與策略一致）會自動加上。
  - 統計：摘要、資金曲線與回撤、按出場原因／多空／年的分組表、運行參數、被拒指令。
  - 改參數重跑：預填這次的參數，改完點「運行」。後台調用 `python -m fx backtest`，同時最多 2 個，其餘排隊；完成後可打開新結果或與原結果對比。
- **對比**：統計並排（不同的行加底色，較好綠、較差紅）、參數差異、資金曲線疊圖。
- **時間**：右上角切換「本地時間 / UTC」，默認本地時間；只改顯示，K 線一律按數據的 open_time 放置（H4/D1 以紐約 17:00 為日界）。
- **保留段**：平台不提供保留段。重跑的結束日期最晚是保留段起點（不含），前後端都會拒絕，也從不傳 `--holdout`；K 線接口不給保留段的行情，只有打開一次標了保留段的回測時，才給該回測區間之內的那部分。保留段只能從命令行顯式運行。
- 安全：只綁 127.0.0.1，只接受 Host 為 127.0.0.1／localhost 的請求；回測編號、品種、週期都過白名單，讀不到 `runs/`、`data/` 之外的文件。
- 策略的可選聲明（都不是策略協議的必填項）：類屬性 `title`（中文名）、`param_labels`、`indicator_labels`（中文標籤），方法 `chart_overlays()` 返回 `[{"kind": "sma"|"ema", "period": n, "price": "mid"|"display", "label": "…"}]`。
- 代碼：`src/fx/web/`（`server.py` HTTP、`api.py` 數據接口、`bars.py` K 線取數、`jobs.py` 重跑隊列、`static/` 前端）。K 線取數讀 `data/m1`（M1）和 `data/derived`（其他週期），所以導入數據後要先 `build-derived`。

### 第三方庫

| 庫 | 版本 | 來源 | 許可證 | sha256 |
|---|---|---|---|---|
| TradingView Lightweight Charts（standalone 生產版） | 4.2.3 | `https://unpkg.com/lightweight-charts@4.2.3/dist/lightweight-charts.standalone.production.js` | Apache-2.0（全文見同目錄 `lightweight-charts-LICENSE.txt`） | `c7dda807d662a95b3d257119ed315cec669e3bdf5aaece75c480a39307f23540` |

文件在 `src/fx/web/static/vendor/`，頁面不從網上加載任何東西。
