# 外匯交易系統

目前有數據層（階段一）、回測引擎（階段二）、分析平台（階段四）與策略生成流程的工具（階段五）。規劃見 `規劃文檔.md`。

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
- 策略協議：`on_bar(ctx)` 返回 `None` 或 `Open(方向, stop, target=None, indicators={}, size_factor=1.0)` / `Modify(stop=, target=, clear_target=False)` / `Close(reason, indicators={}, fraction=1.0)` / `PlaceOrder(kind, 方向, price, stop, target=None, size_factor=1.0, expire_at=None, expire_bars=None)` / `CancelOrder(reason)`。`ctx.bars(tf, n)` 只給已收盤的 K 線副本；指標在切片上現算。`ctx.order` 是當前掛單、`ctx.closed_trades` 是判定時刻之前已平倉的成交（只讀）。分批平倉、掛單的成交規則見 `docs/策略生成/規則單模板.md` 的「引擎統一行為」第 7–10 條。
- 命令行：`python -m fx backtest [--segment tune|validate | --start --end] [--strategy ma_cross] [--symbol EURUSD] [--tf M15] [--cost data|fixed --spread 點] [--slippage 點] [--lots 手 | --risk 百分比] [--param 名=值] [--tag 標記]`。`--tag` 附加在 run_id 末尾（分析平台重跑時用來避免同秒重名）。默認值在 `config/settings.yaml` 的 `backtest:`。
- 輸出：`runs/<run_id>/`（不入庫）下 `trades.json`、`rejects.json`、`params.json`、`summary.json`；用了掛單時另有 `orders.json`。成交仍一筆一行：分批平倉的各次記在該行 `partial_exits`（`lots` 是開倉手數、`exit_lots` 是最後一次平倉的手數，盈虧與成本是合計，點數按開倉手數加權），掛單入場的記在 `entry_order`（在一根 M1 中途成交的，之後出場時的 `mfe_pips`／`mae_pips` 含成交那根整根的高低點，其中有成交之前的部分，會略為高估；成交當根就出場的以成交價為起點，不受影響）；這幾欄只在用到時出現，不用新能力的策略成交記錄與之前逐值相同。
- 保留段（2024 起）：守衛在引擎入口 `run_backtest` 裡——實際回測區間觸及保留段而沒有顯式放行（`HoldoutPass`）就拋 `HoldoutError`；放行時追加一行到 `holdout_usage.log`（入庫）。命令行加 `--holdout` 走的就是這條路；截斷測試、`strategy verify`、`strategy sample` 都經過 `run_backtest`，因此一樣受保護。
- 成交規則與時刻約定見 `engine.py` 開頭註釋。
- 路徑覆蓋：環境變量 `FX_DATA_DIR`、`FX_RUNS_DIR`（一般為 `FX_<settings 鍵名大寫>`）優先於 `config/settings.yaml`。測試和分析平台的重跑用它把數據根、結果目錄指到別處。**`holdout_log` 例外**：不接受環境變量覆蓋（否則等於能悄悄繞開保留段記錄）；測試要寫到別處就顯式傳 `HoldoutPass(log_path=...)`，`tests/conftest.py` 也把進程內的記錄位置統一改指臨時文件。
- 倉位比例 `size_factor` 取值 (0, 1]：引擎按回測的倉位設定算出手數後乘以它，再按手數步長向下取整；低於最小手時這次開倉被拒並記進被拒指令，不會抬回最小手。成交記錄多一欄 `size_factor`，分析平台成交詳情顯示「倉位比例」。默認 1.0 時結果與加這一項之前逐筆相同。
- 策略參數比較前取整：`ctx.round_price(x)` 按品種 `digits`（`config/symbols.yaml`）十進制四捨五入，恰好一半進位、負數遠離零。為了吸收浮點誤差（均線真值 1.127905 存成 1.1279049999999984），先規整到 digits+4 位再取整；真值離「一半」不到 0.5×10^-(digits+4) 卻不等於一半時會判錯（n < 2000 根報價的平均不會出現這種情況）。
- `Close(reason, indicators={})` 可帶平倉時的指標快照，記進成交的 `exit_indicators`。

## 策略生成流程

把別人的交易思路做成策略：**思路 → 規則單 → 實現 → 校驗 → 凍結**，每一步都有機器把關，防止 AI 偷看未來數據、偷加規則單上沒有的邏輯、或看了回測成績反過來改規則。規格見 `docs/策略生成/規則單模板.md` 和 `docs/策略生成/系統prompt.md`。

每個策略一個目錄 `strategies/<代號>/`（入庫）：`規則單.md`（唯一依據）、`來源/`（原始材料，只增不改）、`strategy.py`（實現，約定有 `Strategy` 類和 `DEFAULTS` 字典）、`校驗記錄.json`、`凍結.json`、`抽查/`。系統自動發現這些策略，`backtest --strategy <代號>` 和分析平台都能用；只有規則單沒有實現的目錄會被跳過，加載失敗的策略會報出是哪個、為什麼，不影響其他策略。完整示例見 `strategies/ma_cross_demo/`（內置均線交叉照流程走了一遍，已凍結 v1）。

**三個角色**（不能由同一次對話兼任）：

1. **寫規則單的**：讀 `來源/`，按模板寫 `規則單.md`；含糊處寫進「未決問題」等用戶裁定，自己補的標〔AI補完〕並寫補完記錄；不看任何回測結果。寫完跑 `lint`。
2. **寫實現的**：只看規則單（不讀 `來源/`），寫 `strategy.py`；每段邏輯旁標 `# [E1]` 這樣的規則編號，`DEFAULTS` 與參數表逐項相同。寫完跑 `lint` 和 `verify`。
3. **抽查的**：只拿規則單和 `sample` 生成的幾筆成交記錄（含前後 K 線），逐筆核對是否符合規則。

**五條命令**：

```sh
.venv/bin/python -m fx strategy lint <代號> [--json]   # 查規則單格式＋靜態查實現；有錯誤返回碼非零
.venv/bin/python -m fx strategy verify <代號>          # 動態查實現：截斷測試、重跑兩次相同、有無成交、參數兩端
.venv/bin/python -m fx strategy sample <代號> --n 5    # 抽 5 筆成交連同 K 線寫到 strategies/<代號>/抽查/
.venv/bin/python -m fx strategy freeze <代號>          # 凍結：寫凍結.json，更新規則單的狀態與凍結記錄
.venv/bin/python -m fx backtest --strategy <代號> --segment tune   # 凍結後才開始看成績
```

另有 `python -m fx strategy list` 列出全部策略的凍結狀態和加載失敗原因。

- **lint** 對照模板（第二版）的寫法規定逐條查。第二版的要點：出處有〔原文〕〔轉述〕〔AI補完〕〔用戶裁定〕四種；可選的「定義」段（D1…，舊規則單沒有這段等同「無」）；規則可以用縮進子項寫成多行，子項同樣查含糊詞和數字；允許範圍可寫「固定」；類型可寫「未指定」；基本信息必填「價格口徑」「點」「取整」（取整要寫明小數位數，與 digits 一致）；未決問題標〔必答〕或〔可照現狀〕（可再加〔引擎缺口〕），下面要有「原話」「現狀」「選項」三個子項，lint 輸出分開列兩類的數量。逐條查的內容：段落齊全與順序、基本信息、規則行格式與出處、編號與段落、止損／止盈與出場／入場條數、做多做空組合、含糊詞（詞表在 `config/含糊詞表.txt`，加詞直接加一行）、正文裡沒用參數名的數字（警告）、反引號名字與參數表、參數表格式、所需數據、未決問題、補完記錄與裁定記錄、與凍結版本是否一致。有 `strategy.py` 時用 `ast`/`tokenize` 靜態查（不 import、不執行）：規則編號與代碼標註一一對應、`DEFAULTS`（與可選的 `RANGES`）與參數表相同、不訪問底線開頭的屬性、不用 `getattr/eval/open` 等、import 白名單、不用系統時間和隨機數、不讀寫文件、`DEFAULTS` 之外的字面數字（警告）、`ctx` 只用系統 prompt 列出的屬性。凍結後策略依賴的系統代碼改過時 lint 給警告；用凍結時的區間跑 verify、成交逐筆相同，verify 會在 `凍結.json` 記下「已確認的系統代碼指紋」（`deps_confirmed`），警告消失，版本不變。未決問題沒清空時 lint 通過但標「不可凍結」。
- **verify** 先跑 lint，有錯誤就停；默認在調參段的 2019-01-01 至 2019-07-01 上跑（`--start/--end` 可改，但必須整段在調參段內）。只給筆數和通過與否，**不輸出任何盈虧、勝率**，也不往 `runs/` 寫東西。零成交標「需查原因」。結果寫 `校驗記錄.json`，記規則單與 `strategy.py` 的 sha256。
- **sample** 與 verify 同一區間，按固定種子抽成交（盡量覆蓋多空和不同出場原因），列出成交記錄（不含盈虧）、入場時刻「所需數據」各週期看得到的 K 線、持倉期間到出場的判定週期 K 線；只列出場時刻之前已收盤的 K 線。
- **freeze** 的條件：lint 無錯誤、未決問題為「無」、有一份與當前兩個文件指紋相符且全部通過的校驗記錄。規則單指紋不含「狀態」一格和「凍結記錄」段落（這兩處由 freeze 自己寫）。凍結後改了任何一個文件，lint 報「與凍結版本不一致，改動須升版本」：把版本號加一、狀態改回「草稿」，重新 verify、freeze；舊版本的記錄留在 `凍結.json` 的 `history` 裡，凍結過的規則編號不能從規則單上消失（要刪就寫「已刪除」）。
- **依賴也看得見**：凍結指紋只蓋規則單和 `strategy.py`，蓋不到指標庫、取整、引擎。所以凍結時另記兩樣：這些系統代碼的 sha256（`indicators.py`、`backtest/strategy.py`、`engine.py`、`gate.py`、`costs.py`、`data/resample.py`），以及校驗區間上的成交 sha256。之後系統代碼改了，lint 給警告、回測的凍結狀態註明「凍結後系統代碼改過」；verify 若發現文件沒改而成交變了，判失敗，lint 報錯要求升版本重新凍結。
- 回測輸出的 `params.json` 記 `strategy_freeze`（已凍結 v幾／未凍結／與凍結版本不一致，以及兩個文件的 sha256），分析平台回測列表的「凍結」欄顯示它。
- 靜態檢查擋的是無意和偷懶的越界，不是蓄意攻擊；截斷測試是第二道。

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
