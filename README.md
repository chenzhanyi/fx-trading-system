# 外匯交易系統

## 目前狀態一覽

- **系統組成**包括歷史行情、MT4 只讀橋接、回測引擎、分析平台、收件庫、策略生成、批量篩選、影子運行與 Windows 研究工作站。
- **資料流**由歷史 M1 開始，依序經過派生週期與資料品質檢查 → 策略規則單與實作 → `lint`、`verify`、抽查與凍結 → 兩輪制 v2 首輪篩選 → 相關性去重 → 同一凍結版本的第二輪保留段驗證 → 影子運行。影子管道用 MT4 收到的已收盤 M1 模擬交易，並保存獨立賬本。
- **主要指令**統一用 `.venv/bin/python -m fx` 執行。歷史資料可在「歷史數據」切換自動更新與離線保存，研究派工服務負責背景更新。`serve` 啟動分析平台，`bridge` 接收即時行情。`strategy verify <代號>`、`strategy freeze <代號>` 與 `screen <代號>` 驗證、凍結及篩選策略。`shadow run` 處理影子行情。
- **批次整合**涵蓋第 3 批佣金與穿價成交、第 4 批點差報告與下限、第 5 批共用指標庫、第 6 批觸發頻率預檢、第 7 批帳戶風控（已合併進 `main`，官方預設 `risk_account.enabled: false`）、第 8 批影子增量 K 線（預設關閉）及第 9 批共用篩選入口與模組拆分。影子行情主備切換亦已合併進 `main`。第 2 批 `settings.local.yaml` 已放棄，對應分支已刪除。
- **行情主備**設定 EURUSD、XAUUSD 由 `fxcm-usdreal03` 主供、`fxcm-usddemo02` 備援。路由定義見 [影子行情設定](config/shadow_feed_merge.yaml)。
- **影子自動加入與研究派工**已啟用：通過 cohort 去重及第二輪驗證的同版凍結策略可按設定自動建立影子管道；算力池以影子管道優先，剩餘容量供篩選／調優工作站派工，容量不足時保留隊列。
- **策略排序**提供分品種逐年檢驗和影子輪換試算。詳見[選擇器研究、紙上查核與工作站診斷](docs/選擇器研究與紙上查核-2026-12-16.md)。
- **文件導覽**從[文件索引](docs/索引.md)開始。開發背景見[規劃文檔](規劃文檔.md)、[開發日誌](docs/開發日誌.md)與[歷史開發排程](docs/開發排程.md)。

## 安裝

在解壓後含有 `pyproject.toml` 的目錄執行。安裝 `requirements.txt` 的鎖定版本需要 Python 3.12 或以上。

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -e .
.venv/bin/python -m fx serve
```

在瀏覽器開啟 `http://127.0.0.1:8801/`。要跑回測或篩選，先依下節準備行情。使用 OANDA 補行情時，在自己的環境變量或本機 `.env` 設定 `OANDA_API_KEY`。

## 使用

Mac 日常啟停可使用菜單欄的 **外匯系統管理.app**，統一管理控制台、行情接收、影子和 SSH 轉接，支援整套或單項啟停。範圍、狀態含義及重建方法見[系統管理工具](docs/系統管理工具.md)。

```sh
.venv/bin/python -m fx import-archive    # 只從原包補缺失的 2015–2023 整年 M1，完整時不需要 ZIP
.venv/bin/python -m fx fetch-oanda       # 用 OANDA 補 2024-01-01 至今（續傳、可重跑）
.venv/bin/python -m fx build-derived     # 合成或核對 M5/M15/H1/H4/D1，有增量的年份讀取時合成
.venv/bin/python -m fx quality-report    # 生成 reports/data_quality.md 與 .json
.venv/bin/python -m fx data spread-report --symbol EURUSD  # 比較歷史／實時 M1 點差
.venv/bin/python -m fx backtest --segment tune          # 示例策略、EURUSD、M15、調參段
.venv/bin/python -m fx serve             # 分析平台：http://127.0.0.1:8801/（--port 換端口）
.venv/bin/python -m fx bridge            # MT4 接收端（默認 127.0.0.1:8790）；bridge status 看狀態，bridge sim 模擬 EA
.venv/bin/python -m pytest               # 測試（不連網、不讀真實數據）
.venv/bin/python -m pytest -m slow       # 另跑讀真實數據的慢測試（EURUSD 2019 截斷測試）
```

`import-archive`、`fetch-oanda`、`build-derived`、`quality-report` 均可用 `--symbols EURUSD XAUUSD` 限定品種。命令列 `fetch-oanda` 直接處理交易品種，獨立於頁面訂閱。品質報告預設涵蓋所有已管理品種。品種規格在 `config/symbols.yaml`，路徑與參數在 `config/settings.yaml`。

## 數據說明

- M1 年度底檔存於 `data/m1/<SYMBOL>/<年>.parquet`，時間為 UTC 開盤時刻。新收盤及回補的分鐘另存於 `data/history_updates/m1/<SYMBOL>/<年-月>.parquet`，按時間合併讀取，底檔優先。欄位為 `time`、`bid_*`、`ask_*`、`volume`、`source`。
- `archive` 是 2015–2023 的 FXCM 歷史包，`oanda` 是 2024 起 OANDA 已收盤行情。較早缺口補入的實際報價按來源分別標記 `oanda-gap` 和 `fxcm-public`。後者沒有成交量，M1 保留空值。
- **volume 含義不同**：歷史包是成交量（帶小數），OANDA 是報價次數（整數），不可跨來源比較。
- 派生週期：`data/derived/<TF>/<SYMBOL>/<年>.parquet`，可由 M1 完全重建。M5/M15/H1 按 UTC 對齊；H4/D1 以紐約 17:00 為日界（含夏令時）。`close_time` 為名義收盤時刻；跨來源的 K 線 `source` 為 `mixed`。
- 合成函數：`fx.data.resample.resample(m1_df, timeframe)`。

## 回測

- 代碼：`src/fx/backtest/`。`gate.py` 時鐘閘口（策略唯一的取數入口）；`engine.py` 成交模擬；`strategy.py` 策略協議與指令；`costs.py` 成本模型與手數；`ledger.py` 賬本輸出；`segments.py` 保留段守衛；`truncation.py` 通用截斷測試。示例策略在 `src/fx/strategies/ma_cross.py`。
- 策略協議：`on_bar(ctx)` 返回 `None` 或 `Open(方向, stop, target=None, indicators={}, size_factor=1.0)` / `Modify(stop=, target=, clear_target=False)` / `Close(reason, indicators={}, fraction=1.0)` / `PlaceOrder(kind, 方向, price, stop, target=None, size_factor=1.0, expire_at=None, expire_bars=None)` / `CancelOrder(reason)`。`ctx.bars(tf, n)` 只給已收盤的 K 線副本；指標在切片上現算。`ctx.order` 是當前掛單、`ctx.closed_trades` 是判定時刻之前已平倉的成交（只讀）。分批平倉、掛單的成交規則見 `docs/策略生成/規則單模板.md` 的「引擎統一行為」第 7–10 條。
- 指標庫 `src/fx/indicators.py` 是策略共用實作，提供 `sma`、`ema`、`rma`、`true_range`、`atr`、`atr_series`、`rsi`、`adx`、`bollinger`、`donchian`、`macd`。策略公式相符時優先使用庫函數，避免策略自行實作造成計算差異。公式、NaN 與預熱規則見 `docs/策略生成/系統prompt.md` 的「指標實作約定」。
- 命令行：`python -m fx backtest [--segment tune|validate|holdout] [--start UTC --end UTC] [--strategy ma_cross] [--symbol EURUSD] [--tf M15] [--cost data|fixed --spread 點] [--spread-floor 點] [--slippage 點] [--commission 美元/手] [--trade-through 點] [--lots 手 | --risk 百分比] [--param 名=值] [--tag 標記]`。`--tag` 附加在 run_id 末尾（分析平台重跑時用來避免同秒重名）。`--segment holdout` 的結束日沒有預設值，必須另給 `--end`；一般策略若覆蓋保留段，還須加 `--holdout`，而兩輪制家族必須走 `screen-holdout`。
- `--commission` 是每手往返佣金（`backtest.commission_usd_per_lot`），按各次平倉手數扣除（含分批平倉）。`--trade-through` 設定限價單／止盈觸發所需的額外穿價幅度（`backtest.trade_through_pips`），成交仍按掛單價／止盈價，設為 0 則觸價即成交。若限價單開盤滿足穿價觸發門檻且同時越過止損，按開盤價入場並立即按開盤價止損。兩個設定均預設為 0。變更成本口徑後須重新 verify。若 verify 失敗，修正策略或設定後再次 verify；規則單與策略碼未變時 freeze 會拒絕重複凍結同一版本。
- `--spread-floor` 僅作用於 `--cost data`，覆蓋 `backtest.spread_floor_pips` 中該品種的下限；目前設定為 `{}`（停用）。該品種的設定值非 `null` 時使用 `--cost fixed` 會被拒絕。下限會擴大低於下限的 M1 OHLC 買賣價差。調整設定後須重新 verify。分析平台的網頁重跑不套用此下限。
- 使用 `.venv/bin/python -m fx data spread-report --symbol EURUSD [--years 年份 ...] [--live-source 來源] [--out 目錄]` 比較歷史與即時 M1 點差。`--symbol` 必填，`--years` 可選擇一個或多個 UTC 年份，`--live-source` 可限定即時來源。Markdown 與 JSON 預設寫入 `reports/spread`。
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

- **lint** 對照模板（第二版）的寫法規定逐條查。第二版的要點：出處有〔原文〕〔轉述〕〔AI補完〕〔用戶裁定〕四種；可選的「定義」段（D1…，舊規則單沒有這段等同「無」）；規則可以用縮進子項寫成多行，子項同樣查含糊詞和數字；允許範圍可寫「固定」；類型可寫「未指定」；基本信息必填「價格口徑」「點」「取整」（取整要寫明小數位數，與 digits 一致）；未決問題標〔必答〕或〔可照現狀〕（可再加〔引擎缺口〕），下面要有「原話」「現狀」「選項」三個子項，lint 輸出分開列兩類的數量。逐條查的內容：段落齊全與順序、基本信息、規則行格式與出處、編號與段落、止損／止盈與出場／入場條數、做多做空組合、含糊詞（詞表在 `config/含糊詞表.txt`，加詞直接加一行）、正文裡沒用參數名的數字（警告）、反引號名字與參數表、參數表格式、所需數據、未決問題、補完記錄與裁定記錄、與凍結版本是否一致、全文不許出現別的點數單位（pip、pips、point、points、小點、微點，大小寫不敏感、按獨立詞；反引號裡的參數名如 `entry_rev_pips` 和參數表的名稱欄不算；錯誤，S19）。有 `strategy.py` 時用 `ast`/`tokenize` 靜態查（不 import、不執行）：規則編號與代碼標註一一對應、`DEFAULTS`（與可選的 `RANGES`）與參數表相同、不訪問底線開頭的屬性、不用 `getattr/eval/open` 等、import 白名單、不用系統時間和隨機數、不讀寫文件、`DEFAULTS` 之外的字面數字（警告）、`ctx` 只用系統 prompt 列出的屬性。凍結後策略依賴的系統代碼改過時 lint 給警告；用凍結時的區間跑 verify、成交逐筆相同，verify 會在 `凍結.json` 記下「已確認的系統代碼指紋」（`deps_confirmed`），警告消失，版本不變。未決問題沒清空時 lint 通過但標「不可凍結」。
- **verify** 先跑 lint，有錯誤就停；默認在調參段的 2019-01-01 至 2019-07-01 上跑（`--start/--end` 可改，但必須整段在調參段內）。只給筆數和通過與否，**不輸出任何盈虧、勝率**，也不往 `runs/` 寫東西。校驗通過但零成交的策略標為「待優化」，照常進入凍結流程。結果寫 `校驗記錄.json`，記規則單與 `strategy.py` 的 sha256。
- **sample** 與 verify 同一區間，按固定種子抽成交（盡量覆蓋多空和不同出場原因），列出成交記錄（不含盈虧）、入場時刻「所需數據」各週期看得到的 K 線、持倉期間到出場的判定週期 K 線；只列出場時刻之前已收盤的 K 線。
- **freeze** 的條件：lint 無錯誤、未決問題為「無」、有一份與當前兩個文件指紋相符且全部通過的校驗記錄。規則單指紋不含「狀態」一格和「凍結記錄」段落（這兩處由 freeze 自己寫）。凍結後改了任何一個文件，lint 報「與凍結版本不一致，改動須升版本」：把版本號加一、狀態改回「草稿」，重新 verify、freeze；舊版本的記錄留在 `凍結.json` 的 `history` 裡，凍結過的規則編號不能從規則單上消失（要刪就寫「已刪除」）。
- **依賴也看得見**：凍結指紋只蓋規則單和 `strategy.py`，蓋不到指標庫、取整、引擎。所以凍結時另記兩樣：這些系統代碼的 sha256（`indicators.py`、`backtest/strategy.py`、`engine.py`、`gate.py`、`costs.py`、`data/resample.py`），以及校驗區間上的成交 sha256。之後系統代碼改了，lint 給警告、回測的凍結狀態註明「凍結後系統代碼改過」；verify 若發現文件沒改而成交變了，判失敗，lint 報錯要求升版本重新凍結。
- 回測輸出的 `params.json` 記 `strategy_freeze`（已凍結 v幾／未凍結／與凍結版本不一致，以及兩個文件的 sha256），分析平台回測列表的「凍結」欄顯示它。
- 靜態檢查擋的是無意和偷懶的越界，不是蓄意攻擊；截斷測試是第二道。

## 策略生成頁（批量生成）

分析平台的「策略生成」頁把上面三個角色串成一條可批量啟動的流程。後端使用本機 Claude Code（`claude -p`）或 Codex（`codex exec`）按 `docs/策略生成/系統prompt.md` 的對應章節寫規則單、寫實現、抽查。設置在 `config/settings.yaml` 的 `gen:` 段。

- **切換 CLI**：在「策略生成」頁頂部的「策略生成工具」選 Claude Code CLI 或 Codex CLI。兩個工具各自使用本機的登入狀態，Codex 可用 `codex login status` 確認。選擇存入 `.cache/stratgen/_provider.json`，重啟後保留。切換會解除舊工具造成的額度暫停，排隊與新啟動的任務使用新工具。已開始的任務沿用啟動時的工具。額度用盡或出錯的任務可以勾選「啟動／繼續所選」從停止的步驟重試。
- **各階段選 Agent**：規則單（含 AI 裁定）、實現和抽查可各選一個本機 Agent，選「使用全域工具」則沿用原有 CLI 與模型設定。Agent 的 CLI、模型與推理力度存於本專案 `config/settings.yaml` 的 `gen.agent_profiles`，後台選擇存於 `.cache/stratgen/_agent_roles.json`。指定 Agent 時，該階段採用 Agent 自己的模型和力度。任務開始時採用當時的設定，實際執行的 Agent 和模型可在任務詳情查閱。如果指定 Agent 的額度用盡，換掉所有使用該 Agent 的階段後便可重新啟動停下的任務。
- **Codex 設置**：`gen.codex_bin` 可指定執行檔，`gen.codex_model` 留空採用 CLI 預設，`gen.codex_effort` 預設為 `medium`。每個角色使用獨立臨時目錄，Codex 權限設定只允許讀取角色材料及執行所需的系統檔案，只能寫入交付路徑和允許的計算目錄，命令的網路存取關閉。規則單格式檢查、動態校驗和抽樣仍由平台執行。
- **手動修正**：在策略庫的策略詳情打開「手動修正」，可定位格式問題、編輯規則單或 `strategy.py`、預覽差異，然後確認保存。格式檢查通過後，有實現文件的任務從平台校驗接回流程。修改後須手動確認凍結。已凍結的策略先將原版封存至策略目錄內的 `.versions/vN/<代號>/`，再建立下一版草稿。

- **用法**：`python -m fx serve` 後打開「策略生成」。拖放或選擇 `.md/.markdown/.txt`（每份 ≤ 200 KB，一次 ≤ 20 份），或粘貼文字；可填代號（默認由文件名生成，中文文件名給 `s<日期>_<序號>`；重名拒絕）、品種（默認 EURUSD）、判定週期提示（可空）；可選「抽查全過後自動凍結」（默認不自動）。勾選任務點「啟動／繼續所選」。詳情頁看各步時間線與進度、規則單預覽、格式檢查與校驗結果、抽查報告；有未決問題時逐題作答（「可照現狀的全部照現狀」一鍵），寫實現受阻或抽查不符時可寫補充裁定；可凍結時點「凍結」，凍結後可在策略詳情直接啟動篩選並查看進度與結果。
- **狀態機**（`strategies/<代號>/流程狀態.json`，入庫）：已導入 → 寫規則單中 →（格式錯誤 ⟹ 規則單未通過；有未決問題 ⟹ 等裁定）→ 作答後併入裁定中（引擎缺口題選「保留要求」⟹ 引擎做不到，不調 AI）→ 寫實現中（AI 報告規則單有歧義 ⟹ 實現受阻；格式檢查或校驗不過 ⟹ 實現未通過）→ 抽查中（有「不符合」⟹ 抽查不符；沒有可讀結論 ⟹ 抽查沒有結論）→ 可凍結 → 已凍結。校驗通過但零成交時，記為「待優化」，跳過成交抽查，依任務設定自動凍結或等手動凍結。另有排隊中、中斷（平台重啟時正在跑或排隊的）、已取消、額度用盡（整個隊列暫停，頁面上點「恢復隊列」）、出錯。判定一律由後端自己跑格式檢查、校驗（默認 2017-01-01 至 2020-01-01）、抽樣，不採信 AI 自己說的結果。用戶的作答逐字存成 `來源/裁定-<時間>.md`。每步結束 `git add strategies/<代號>` 並只提交這個路徑（不 push）。
- **日誌**：每步的原始輸出（stream-json）、進度行、stderr、所用參數與權限設置在 `.cache/stratgen/<代號>/`（不入庫）。
- **隔離**（導入的說明是不可信內容）：每次調用在系統臨時目錄下新建一個工作目錄，只放這個角色可看的文件的副本（寫規則單：來源、模板、系統 prompt、品種規格；寫實現：規則單、策略協議、指標庫、示例，**沒有來源**；抽查：規則單、最新抽樣文件、模板的「引擎統一行為」一節）。產出按白名單拷回，來源只收新增文件。Claude Code 用 `dontAsk` 和每步的權限清單限制寫入與命令，關閉使用者設定、鉤子、插件、MCP、聯網與子代理。其 Python 命令以及平台的校驗與抽樣由 macOS `sandbox-exec` 執行。
- **寫接口**：除了本機 Host、`application/json`，還要帶服務啟動時生成、嵌在頁面裡的令牌（`X-FX-Token`），防跨站請求觸發本機 AI 運行。
- 測試用 `tests/fixtures/fake_claude.py`（假的 `claude` 可執行文件）驅動整個狀態機，不調模型。

## 收件庫

把影片思路交接包放在 `收件/` 或子資料夾，啟動控制台後打開「收件庫」並點「掃描收件」。支援 `.docx`、`.md`、`.markdown` 和 `.txt`。每次開啟預設只列可直接轉換的想法。點「全部」或「篩選」可看其他狀態。「需處理」顯示轉換失敗或需要人工核實的生成任務。

「原稿待核實」列出正文、規則或清單有疑問的想法，另可展開查看讀不到想法的檔案。這些原稿仍可查看，手動轉換和自動投遞均會先攔下。核對並補齊原稿後再點「掃描收件」。既有生成與凍結紀錄保留。

同一交接包的主想法、研究子問題與變體分開計數。每個獨立想法按編號讀取正文，附屬項目保留在原稿，確有依賴的母項規則在來源稿中另列。打開想法可核對原文提及的品種和預設試跑品種。原稿核對只檢查文件結構，策略表現仍須透過回測與篩選驗證。

「收件紀錄」可查看來源統計、上次計劃與投遞紀錄。有效交接包優先按影片 ID 分組，找不到 ID 才用整理後文字的 SHA-256 前 10 碼。每組選一份代表檔，其餘列為「同來源其他檔案」，可能包含文字不同的版本。點想法名稱可看來源稿，展開「來源檔案與可轉換度」可查看其他版本與代表檔的文字是否一致，以及評分依據。

勾選想法後可以批量標記，或用「設定批量轉換」設定並發、啟動時段和每個窗口的上限。批量轉換預設由 AI 補完未決問題，並在通過生成流程後凍結。轉換採用任務啟動時「策略生成」頁的全域工具與各階段 Agent 設定，可在收件庫看進度，點策略代號進入規則單和校驗明細。

「暫停排入」讓已啟動的任務繼續處理。「取消計劃」也會要求停止本計劃中正在轉換的任務。每個任務入隊前會先保存代號及額度窗口的啟動時間，控制台重啟後可按同一筆記錄續跑。完成並凍結的策略會列入待篩選清單，正式篩選使用下節的指令。收件索引與原始材料存放在 `收件/`，標記和導入記錄保存到 `strategies/_收件庫.json`。

## 影子運行

一條影子管道綁定一個行情來源和一個已凍結策略。啟用前確認該來源正在收到收盤後的 M1。品種、週期和策略參數取自凍結版本。資金、手數、點差模型和滑點沿用 `config/settings.yaml` 的回測設定，註冊時可以覆蓋初始資金、手數或風險比例和滑點。

策略詳情可直接啟動生成策略的凍結流程，或凍結通過現有 lint／verify／抽查資格檢查的手寫策略，也可把當前凍結版本加入影子管道；頁面會要求選擇實時數據頁已列出的來源。正常自動加入要求同一凍結版本通過第二輪。人工特批另行處理。排序與試算不授予交易資格。

新增品種時，在 `config/symbols.yaml` 填品種規格和交易時段，在 `bridge.symbol_map` 填券商代號，準備相應品種的凍結策略，再以 `shadow add` 新增管道。券商實際報價位數有差異時，可用 `shadow.source_digits` 依行情來源及品種指定新管道使用的位數。註冊時的品種規格會寫入該管道賬本。歷史回測使用 `config/symbols.yaml` 的規格。

```sh
python -m fx shadow add eur-demo --strategy ma_cross_demo --source sim-broker-demo --simulated
python -m fx shadow run
python -m fx shadow status eur-demo
python -m fx shadow compare eur-demo
```

第一條指令的 `--source` 填實時數據頁的來源代號。範例使用模擬 EA，啟用後可用 `bridge sim --tail-minutes 15` 讓模擬器繼續產生當前行情。真行情來源省略 `--simulated`。控制台「影子運行」頁會更新管道狀態、持倉、待處理指令和最近 50 筆平倉。

- 成績由管道啟用起算，之前同一來源的 M1 只用於暖機。收到的新 M1 必須已收盤。有較新的 M1 已到達時，交易時段內缺棒會顯示「等待補發」。如果後續行情尚未到達，應收 M1 在收盤後逾期會顯示「行情停更」，寬限時間取 `bridge.live_max_delay_s`（預設 180 秒）。週末、每日休市和已設定的特殊休市顯示「休市」，較早未補回的缺棒仍會提示。
- 各管道在 `data/shadow/<管道代號>/ledger.sqlite3` 保存策略快照、已採用行情、獨立資金及成交賬本。已採用的 M1 不受後續報價修訂影響。補發棒可以填補尚未處理的缺口，賬本會記錄補發數量。
- 重啟 `shadow run` 會先用已採用的行情重建策略狀態，再處理新行情。停程序時保留持倉和指令。`shadow compare` 從同一份行情重新執行策略，逐筆對照成交、掛單、拒單和最後狀態。

### 行情主備自動切換

`config/shadow_feed_merge.yaml` 的 EURUSD 和 XAUUSD 採用 `failover`。以 `--source fxcm-usdreal03` 註冊的管道使用 Real03 為主、Demo02（`fxcm-usddemo02`）為備。路由是否啟用取決於管道註冊的來源，已註冊為 Demo02 的管道仍讀取 Demo02。**目前** `shadow.auto_enroll.sources` 兩個品種都設為 Demo02，因此自動加入的管道不使用這條 Real03 主備路由；如需自動加入管道走主備路由，來源需設為 Real03。

每個 UTC 分鐘優先採用主源的完整 bid/ask M1。主源該分鐘無有效報價時，備源有完整 M1 即等待至收盤後 `grace_seconds`（目前 120 秒），若主源先送來更晚的有效 M1，則可立即用備源補上該分鐘。主源的有效 M1 恢復後自動切回。兩源都缺棒時沿用休市和缺棒規則，交易時段內只有兩源都確認券商無報價才可略過。已入賬的分鐘保留當時採用的來源和價格。實時輪詢以 Mac 提供的當輪 UTC 時間計算寬限，離線讀取 `ContinuousLiveStore.read(now=None)` 可立即採用可用的備源。

`python -m fx shadow status [管道代號]` 以 `last_bar_source` 顯示目前採用的來源，以 `last_feed_switch` 顯示最近一次切換。每次切換另行追加至 `data/shadow/<管道代號>/feed_switches.jsonl`，欄位為 `time`（M1 的 UTC 開始時間）、`recorded_at`（入賬輪詢的 UTC 時間）、`pipeline`、`symbol`、`from`、`to`、`reason`。`primary_unavailable` 表示切到備源，`primary_recovered` 表示切回主源。

`only_local: true` 讓該路由的策略在 Mac 執行。設為 `false` 且指派工作站時，Mac 仍先選好行情，再用原有協議送往工作站。2026-11-17 Real03 斷檔的固定續接與凍結點差屬於 `merged` 模式。

影子增量 K 線由 `config/settings.yaml` 的 `shadow.incremental_bars` 控制，預設為 `false`，採用全量重播。啟用增量後可設 `shadow.incremental_bars_audit_every` 每隔指定輪數做一次全量稽核，預設 `0` 表示關閉定期稽核。

### Windows 工作站

家裡 `windows-mt4` 經 Tailscale 連到 `100.83.90.53`。SSH、SCP 與行情轉接使用同一份設定，以 `HostKeyAlias=192.168.1.75` 核對原主機金鑰。篩選與調優先核對工作站本地行情 SHA-256，缺檔時會列出品種及年度。研究派工的檔案傳輸量可在 `.cache/remote-timeouts.jsonl` 按 run ID 查詢。辦公室工作站已啟用研究派工，也承載行情和既有影子；具體能力以 `shadow.workers.<代號>.research_enabled` 為準。辦公室 SSH 使用 Tailscale `100.86.44.110:22`，以 `HostKeyAlias=[127.0.0.1]:9090` 核對原金鑰。兩條行情轉接都送到 Mac 的 `127.0.0.1:8790`。

在 `config/settings.yaml` 的 `shadow.workers` 登記主機、SSH 使用者、獨立私鑰路徑和已核對的 known-hosts 檔案。每台可指定 `port`（預設 22）。控制台「影子運行」顯示工作站狀態、上次檢查、管道指派和最後一次成功入賬的執行器。Windows 工作程式用 SSH 啟動，部署和運行均使用已登記的端點。首次更改工作站設定後重啟 `shadow run` 載入；管道指派可從頁面即時切換。

將官方 Python 3.14 Windows x64 嵌入版 ZIP 和相容 wheels 放進本機 `.cache/shadow-worker/python-embed.zip` 及 `.cache/shadow-worker/wheels/`，工作站的 `python` 設為 `runtime\\python.exe`，即可從頁面安裝工作程式。也可執行 `python -m fx shadow deploy-worker <工作站> --runtime <ZIP> --wheels <目錄>`。Mac 傳送凍結策略和已接納的 M1，Windows 回傳模擬執行結果，Mac 寫入正式影子賬本。連線失敗時，Mac 從已入賬行情接續，重連後核對重放指紋才切回遠端。已有桌面客戶端的工作站使用下方原地更新流程保留快取與設定。

已安裝 Windows 執行環境的工作站可從 Mac 使用原有的 SSH 設定安裝桌面客戶端。

```bash
python scripts/deploy_windows_client.py discover windows-office windows-mt4
python scripts/deploy_windows_client.py install windows-office windows-mt4
python scripts/deploy_windows_client.py launcher windows-office --desktop-account administrator
python scripts/deploy_windows_client.py launcher windows-mt4 --desktop-account Administer
```

安裝會保留工作站的執行環境、行情快取與既有設定。首次使用時，請在各台 Windows 以平常的桌面帳號登入，開啟檔案總管的 `C:\FXWorkstation`，雙擊 `Start.cmd`。兩台工作站都使用這個路徑。它會為目前帳號建立桌面、開始功能表和登入啟動捷徑，並開啟 **FX Workstation Client**。

客戶端顯示最近控制端聯繫、實際快取目錄、資源上限和處理中的研究任務。暫停接收後，控制台會等待該站恢復，新篩選任務也可改指派其他工作站或本機。已派出的篩選或調優批次會繼續執行，影子運行照常。

調整資料目錄或資源上限須等當前工作完成。更換快取位置時，請選擇本機磁碟上的空目錄，或只存放經驗證的工作站快取檔案的專用目錄。桌面帳號與 SSH 工作帳號不同時，客戶端會授予工作站安裝目錄的擁有者讀寫該專用快取所需的權限。只更改資料目錄時，資源限制會保留原有的啟用狀態，包括目前關閉限制的 MT4 工作站。

可把券商確認的節假日或提早收市時間加到 `config/settings.yaml`，然後重啟 `shadow run`。每項只影響指定行情來源和品種。時間須包含時區並對齊整分鐘，起始分鐘包含在內，結束分鐘恢復按正常交易時段判斷。配置用於判斷哪些分鐘應有報價，已收到的 K 線仍按原規則處理。以下是格式示例。

```yaml
shadow:
  closures:
    - source: sim-broker-demo
      symbol: EURUSD
      start: "2026-11-25T14:00:00Z"
      end: "2026-11-25T17:00:00Z"
```

## 批量篩選

凍結之後、進入影子運行之前，用歷史數據把站不住的策略淘汰掉。原則是**篩選而非排名**：每條標準是一道過/不過的門，不挑成績最好的。

### 現行兩輪制 v2

目前啟用的規則為 `two_round_v2` 第 2 版，詳見 [screen_v2.yaml](config/screen_v2.yaml)。`config/settings.yaml` 的 `screen_v2.family_ledger`、`screen_v2.second_round_audit` 與 `screen_v2.cohort_dir` 指定家族帳本、稽核及分組資料位置。日常首輪使用 `screen`。

```sh
.venv/bin/python -m fx screen <代號>              # 依凍結的兩輪制快照執行首輪
.venv/bin/python -m fx screen --all               # 提交全部已發現策略並重算 v2 cohort
.venv/bin/python -m fx screen <代號> --workers 4  # 覆蓋並行數
.venv/bin/python -m fx screen --all --workers 4   # 覆蓋並行數並提交全部策略
.venv/bin/python -m fx screen-upgrade <代號> --symbol EURUSD --reason "事前理由" --variant "事前變體"
.venv/bin/python -m fx screen-holdout <家族代號> --symbol EURUSD  # 首輪合格且去重後的第二輪，先於影子
.venv/bin/python -m fx tune-batch run <已提交清單.json> # B 類批次調優流程
```

- A 類首輪的 A1–A3 用調參段 `b_tune`。A1 至少 30 筆且家族樣本數對應的一側 bootstrap 下界為正，A2 是三檔成本壓力均為正，A3 檢查跨年穩定性。A4 在同品種同類的整個 v2 cohort 重算相關性去重。A 類 A5 驗證段門只在 A1–A3 通過後使用，至少 10 筆且下界為正，每個凍結版本一次。
- 只接受帶有有效家族、A/B 分類與來源證據的凍結版本。相同凍結指紋和規則指紋已有結果時會沿用該記錄；相同版本改用新規則會被拒絕。沒有可沿用結果，而該版本的驗證段已使用或留有中斷待核對記錄時，送篩會拒絕。
- B 類沿用五道門及參數鄰域門，兩輪制的 6 年調參段最低 20 筆，3 年驗證段最低 10 筆。每個凍結版本只使用一次驗證段。`screen` 按提交快照中的分類和規則運行，不要改用舊規則結果推斷目前資格。
- `--rerun` 會被 CLI 接受，但在 v2 路徑沒有作用，不能重跑驗證段或繞過每凍結版本一次的使用守衛。
- v2 會拒絕舊制 `--tune-only`。
- `screen-holdout` 要求首輪合格、同一凍結版本及已凍結成本快照。讀取保留段之前先做家族預約，失敗或中斷的預約會封閉家族。通過後才進入常規影子觀察。掛載前還須滿足影子資格，包括至少 3 個日曆月、20 筆完整平倉、所有對帳通過及每筆期望達到首輪下界。
- 升版必須先以 `screen-upgrade` 登記理由與變體，再提交理由文件，才可改策略。升版資格限於尚未使用驗證段且首輪未失敗的家族。家族有升版次數及首輪版本數限制，參數變更理由須在檢視成績前登記。

`screen_v2.yaml` 是篩選門檻的正式來源；下面的「舊五道門」文字僅供理解及重現歷史篩選記錄，不代表目前 v2 所有類別的流程。Web 任務捷徑只會定位到任務中心；一般 Web 篩選依目前規則運行，不等同 CLI 舊制的 `--rerun` 或 `--tune-only`。

### 觸發頻率預檢

`config/settings.yaml` 的 `screen.pregate.mode` 控制首輪預檢，在本機回測或遠端派工前執行。它適用舊五道門和目前兩輪制首輪。校驗記錄的凍結版本、策略程式與規則單指紋都須和目前版本一致；估算成交數為校驗成交數 × 調參段 UTC 日曆天數 ÷ 校驗段 UTC 日曆天數（起日含、迄日不含）。校驗記錄缺失、無效或指紋不符時，預檢為未知，照常篩選。

- `off` 關閉預檢。設定缺少 `screen.pregate` 區塊時也採用此模式。
- `report` 為目前預設，照常完成篩選，在終端顯示估算結果，另寫 `data/screen_pregate/<代號>.json`（隨資料目錄設定）。
- `enforce` 在估算數低於 `screen.pregate.min_projected_trades`（預設 30）時跳過，僅存預檢結果，不記為正式篩選失敗。`python -m fx screen <代號> --no-pregate` 可直接執行本次的正式篩選。

### 舊五道門（歷史記錄）

以下門檻與旗標只描述舊制記錄。

```sh
.venv/bin/python -m fx screen <代號> --rerun         # 舊制：重新動用驗證段
.venv/bin/python -m fx screen <代號> --tune-only    # 舊制：只跑調參段前四門
```

- **只接受**已凍結、規則單和 `strategy.py` 與凍結版本一致、凍結後系統代碼沒改過（或改過但 verify 已確認成交不變）的策略；其他一律拒絕並說明原因。品種和判定週期取自規則單的基本信息。
- **口徑**：固定手數（`screen.lots`，默認 1 手），成績以點計，不複利。「每筆期望（點）」= 每筆的點數按手數加權後取平均（一筆的美元盈虧 ÷ 每點價值 ÷ 固定手數）：策略用 `size_factor` 縮小倉位的筆按比例少算；分批平倉的筆按整筆算。記錄裡另有不加權的平均點數供參考。
- **五道門**（按順序，前一道不過就停，後面標「未查」）：
  1. 筆數：調參段（2015–2020）全段、預設參數、數據點差，成交 ≥ `min_trades_tune`。
  2. 基準為正：同一次回測每筆期望 > 0。
  3. 成本壓力：調參段按 `cost_stress` 每一檔重跑（數據點差上每次市價成交再差 0.5、1.0 點；統一點差取該品種較差水平 `fixed_spread_pips`），每檔每筆期望 > 0。
  4. 參數鄰域：參數表裡每個非「固定」參數單獨上下各挪一步（整數 ±1，小數 ± 允許範圍寬度 × 10%，越界夾到邊界，與預設相同則跳過），其餘取預設；每筆期望 > 0 的鄰居比例 ≥ `neighbor_min_positive_ratio`，且沒有任何鄰居低於「負的基準期望」。凍結的預設參數本身不動（篩選結束時核對 DEFAULTS 與兩個文件指紋）。沒有可挪參數的策略本門不適用、按通過處理。
  5. 驗證段：前四道全過才跑。驗證段（2021–2023）全段、預設參數、數據點差；筆數 ≥ ceil(`min_trades_tune` × 驗證段天數 ÷ 調參段天數)，每筆期望 > 0。
- **驗證段使用記錄** `validation_usage.log`（入庫，只追加，不接受環境變量改位置）：每次動用驗證段追加一行（時間、策略、版本、兩個文件指紋、品種、週期、區間、通過與否）。同一凍結版本再篩選時直接沿用篩選記錄裡門 5 的結果，不重跑也不重記；加 `--rerun` 才重跑並再記一行。使用記錄裡已有這個版本、篩選記錄卻沒有結果時，不加 `--rerun` 會拒絕。驗證段的回測不進緩存。
- **保留段**：篩選組裝區間時先查，調參段或驗證段觸及保留段就拒絕；引擎守衛另擋一次（篩選從不放行保留段）。
- **相關性**（只在 `--all`）：通過五道門的策略按品種分組，比調參段每日盈虧（點，按出場日 UTC 歸日，沒有出場的工作日記 0）的皮爾遜相關係數；高於 `max_correlation` 的一對只留一個——鄰域穩健比例高的留下，並列看調參段筆數多的，再並列按代號字母序。被去掉的標「與 X 高度相關」。不看驗證段成績。
- **輸出**（入庫）：`strategies/<代號>/篩選記錄.json`（凍結版本與指紋、各門的數字與門檻、成本各檔、鄰域每個參數挪動後的結果、運行時間、系統代碼指紋）；`--all` 另寫 `strategies/_篩選總表.json`。
- **並行與緩存**：同一階段的回測放進同一個進程池（spawn）。結果緩存在 `.cache/screen/`（不入庫），鍵是策略指紋、系統代碼指紋、參數、區間、成本、手數、所讀 M1 文件的大小與修改時間；重跑篩選不重算。門檻與檔位在 `config/settings.yaml` 的 `screen:` 段，是在看任何篩選結果之前定的，之後不按結果回頭調。
- 代碼：`src/fx/screen/`（`core.py` 五道門與記錄、`runs.py` 單次回測、緩存與並行、`corr.py` 相關性）。

## MT4 橋接（只讀 EA 與接收端）

Windows 上的 MT4 使用只讀 EA（`mt4/FxBridgeEA.mq4`），每根 M1 收盤把買價 K 線和這一分鐘的點差推給 Mac 上的接收端；接收端校驗、換算成 UTC、落盤，控制台「實時數據」頁顯示連接狀態。協議見 `docs/橋接協議.md`（唯一定義在 `src/fx/bridge/protocol.py`），EA 的安裝步驟見 `mt4/安裝說明.md`。Demo02／Real03 來源的正式接收與心跳已有運行驗收（見[橋接與離網影子驗收](docs/橋接與離網影子驗收-2026-11-18.md)及[管理器統一驗收](docs/系統管理統一驗收-2026-11-20.md)）；該驗收沒有重新編譯或重啟 Windows 上的 MT4 EA。Mac 也可用協議相同的模擬 EA 驗證接收端。

```sh
.venv/bin/python -m fx bridge                 # 啟動接收端（獨立進程；默認只綁 127.0.0.1:8790）
.venv/bin/python -m fx bridge run --port 8791 # 換端口
.venv/bin/python -m fx bridge status          # 在終端機看狀態
.venv/bin/python -m fx bridge sim --hours 3 --speed 60 --disconnect 90+20   # 模擬 EA（見下）
```

- **傳輸**：EA 用 MT4 內置 `WebRequest` 發 HTTP POST JSON（`/bridge/v1/hello`、`/bridge/v1/bars`、`/bridge/v1/heartbeat`），不用 DLL。EA 主動往外連，Windows 不需要開入站端口；MT4 裡要把接收端地址加進「允許 WebRequest 的 URL」。
- **EA**：只讀（源碼裡沒有任何下單、改單、平倉、刪單函數，也不讀賬號、餘額、持倉；測試掃描源碼保證）；1 秒定時器工作，不依賴所掛圖表的 tick；每秒採樣點差，M1 收盤時發 收盤／最大／平均點差和採樣次數；啟動和重連時先問接收端收到哪一根，從那裡用 MT4 歷史分批補發（補發根標 `bf=1`、沒有點差）；發送失敗退避重試，點差記錄隊列有上限，溢出丟最舊的、之後靠補發補上；不彈窗。
- **設置**（`config/settings.yaml` 的 `bridge:`）：`bind`（默認 127.0.0.1；局域網要寫本機的局域網 IP，不收 0.0.0.0）、`port`、`symbol_map`（券商品種名 → 系統品種名，未映射的拒收）、`allow_ips`（可選）、各種上限與門檻。
- **安全**：綁非回環地址時必須有共享令牌（≥ 16 字；環境變量 `FX_BRIDGE_TOKEN`、`bridge.token_file` 指定的不入庫文件、或 `.env` 的 `FX_BRIDGE_TOKEN=`），沒有就拒絕啟動；令牌常數時間比較；可選來源 IP 允許列表；只處理三個 POST 路徑，其餘 404；請求體大小、每包根數有上限；帶 `Origin` 頭（瀏覽器）的拒絕；JSON 嚴格校驗（類型、範圍、時間單調、OHLC 自洽、價格在 point 格子上），不合格整包拒收並記原因。
- **工作站行情**存入 `data/live/<來源>/<品種>/m1/`。來源依工作站和終端實例識別，舊資料仍支援券商伺服器代號。接收端按 UTC 日期寫入 `day/<日期>.parquet`，每包只重寫涉及的分片。超過 3 天的分片合入 `<年>.parquet` 後刪除。每次先寫臨時檔，完成同步後原子改名，中斷後可重做。回測、回測圖表與調參只讀正式歷史。
- **欄位**：`time`（UTC，開盤時刻）、`bid_*`、`ask_*`（OHLC）、`ticks`、`spread_close/max/avg`、`spread_n`（point；補發根為空）、`backfill`、`ask_rule`（賣價怎麼來的：`live_avg` = 買價 + 該分鐘平均點差；補發根 `fill_recent_median` = 最近 240 根實時根平均點差的中位數，實時根不足 10 根時 `fill_spread_now` = 包頭的當前點差）、`ask_spread_pts`、`point`、`digits`、`recv_time`、`offset_s`（換算用的時差）、`offset_from`（`bar` = 實時根自己量的、`history` = 由時差歷史判定）、`time_server`。
- **去重**：按 `time`；實時根優先於補發根（補發根永遠不覆蓋實時根），同類之間後到的覆蓋先到的。
- **時間**：每包帶 `TimeCurrent()`、`TimeGMT()`、`TimeLocal()`；實時根帶自己收盤時的「服務器時間 − GMT」，按 15 分鐘取整。時差歷史按實時根連成段（連續 3 根新值才算換了）。補發根只有服務器時間：只有能唯一判定時差的才換算——落在已觀測的段內，或與相鄰觀測之間沒有夏令時切換日（紐約、倫敦）且兩側時差相同；判不了的**不寫進正式數據**，留檔在 `m1_uncertain/` 並在狀態裡計數提示。換算後在未來（超過 120 秒）的整包拒收；收盤後超過 180 秒才到的實時根記「遲到」照收；EA 電腦時鐘與本機偏差另列。另會定期把實時根與 `data/m1` 同一時刻的中間價對照，錯開一小時反而更接近時提示「時間可能錯了」（只出統計）。
- **缺口**：交易時段內（按 `symbols.yaml` 的週開收市與日內休市，週末不算；節假日未排除）缺的分鐘記為缺口，在回應的 `need` 裡告訴 EA 從哪根補。EA 每包宣稱覆蓋的範圍（`range`），範圍內仍缺的標「MT4 本身沒有（無報價）」，不再要；同一缺口最多要 5 次。
- **狀態文件** `.cache/bridge/status.json`（不入庫；接收端每 5 秒寫一次，日誌 `.cache/bridge/bridge.log`）：每個來源、每個品種的最後一根、延遲、今日根數（今日 = 紐約 17:00 起的交易日）、缺口、點差分佈、最近心跳、拒收計數與原因、時差歷史。路徑可用 `FX_BRIDGE_STATE`、`FX_LIVE_DIR` 覆蓋（測試和演示用）。
- **模擬 EA**（`src/fx/bridge/sim.py`）：與 EA 同一協議、同一工作方式；從歷史檔案取 M1，按整週平移到「現在」附近重放（保留星期和鐘點），**只讀 2023 年及以前的數據**（映射到 2024 年就拒絕）；可加速（虛擬時鐘從「現在 − 時長」走到「現在」，所有根都在過去）、設時差和中途切換（`--switch-at`）、斷線（`--disconnect 起分鐘+分鐘數`）、亂序、重複、壞包、EA 報的小數位（`--digits XAUUSD=2`）。加速重放時「EA 時鐘偏差」和「遲到」會很大，這是加速造成的，按真實時間跑的尾段（`--tail-minutes`）會回到正常。
- 代碼：`src/fx/bridge/`（`protocol.py` 協議、`timeconv.py` 時差、`livestore.py` 落盤、`receiver.py` 接收邏輯、`httpd.py` HTTP 與安全、`status.py` 狀態視圖、`sim.py`／`simcli.py` 模擬 EA）。

## 分析平台

```sh
.venv/bin/python -m fx serve             # 只綁 127.0.0.1，默認端口 8801；Ctrl+C 停止
.venv/bin/python -m fx serve --port 8811
```

瀏覽器打開服務設定的本機網址（預設 `http://127.0.0.1:8801/`）；明確指定 `serve --port` 時，該次服務使用指定端口。控制台資源隨專案提供，使用系統字體與內聯 SVG；頁面功能不依賴外部資源。

在「策略庫」打開已凍結的策略，在「探索性參數回測」選擇調參日期、週期及執行工作站。自動模式探索規則單允許的數值和開關，手動模式比較你指定的候選值，兩者每批最多 32 組。「手動深度」可在調參段比較最多 256 組。各模式都把策略預設參數的基準組計入上限。結果可按成交數、淨損益、回撤、每筆期望值或勝率排序，並打開完整回測。零成交結果保留在批次中。

B 類策略完成深度研究後，可在結果列點「核對送審」，核對規則單的判定週期、凍結版本與完整參數，再點「確認並送審」。同一來源版本只能提名一組。系統沿用正式第一批的固定手數與參數高原規則，通過後才使用第二批資料。該版本通過驗證並經同批比較保留後，送審進度會顯示「正式可用版本」。

選擇 Windows 工作站後，行情檔會傳到該工作站緩存，回測在 Windows 執行，結果送回 Mac。每台工作站依序執行自己的批次。離線時批次保持排隊，服務重啟後會接續，並可從策略詳情打開過往批次。策略只有在實現確實支援其他判定週期、並以 `TUNING_TIMEFRAMES` 宣告時，調優才會提供那些週期。以固定週期撰寫的現有策略仍使用該週期。

平台是一個「後台控制台」：左側導航（點頂欄左上角的按鈕收起；窗口窄於約 1000px 時自動收成圖標列），頂欄是當前頁標題、狀態燈（MT4 接收端：未啟動／等 EA／已連上／斷線；生成任務在跑／排隊／等裁定、隊列暫停、質量統計計算中）、時間顯示切換（本地時間／UTC）和深色／淺色主題切換（記住選擇）。網址：`#/` 總覽、`#/data` 數據、`#/live` 實時數據、`#/strategies[/<代號>]` 策略庫、`#/gen[/<代號>]` 策略生成、`#/screen[/<代號>]` 策略篩選、`#/runs` 回測列表（舊的 `#/list` 會跳過去）、`#/run/<編號>`、`#/compare/<編號,…>`、`#/system` 系統。

- **總覽**（首頁）：置頂的「需要你處理或知道」信號牌（等你裁定的策略、可凍結的策略、生成隊列暫停、與凍結版本不一致或加載失敗的策略、凍結後系統代碼改過、篩選記錄過期、數據停更、質量統計沒算或過期）；開發階段軌道（讀 `config/roadmap.yaml`）；每個品種 M1 的起止、最後一根距今多久、三段的根數；策略按生命週期的分佈；生成隊列的運行中／排隊／等裁定／失敗；最近的回測、篩選、生成活動；保留段與驗證段使用次數和最近一次。每 30 秒自動刷新。
- **歷史數據**顯示設備連線、行情接口、研究行情對齊、補齊進度及缺口。EURUSD、XAUUSD 預設開啟，其他九個品種預設離線。「加入自動更新」同時開啟該品種的工作站採集。研究派工服務分批更新正式資料與補缺，新增分鐘存入月度增量，保留年度底檔。「移至離線」只暫停歷史更新，仍在使用的實時源繼續運作。要關閉採集，可到「實時接收」管理。只改券商品種名稱會保留歷史訂閱狀態。頁首可手動「更新行情與 COT」，底部展開後可查看檔案、根數、技術診斷和重檢。詳見[歷史行情與設備連線核對](docs/歷史行情休市核對-2026-12-17.md)。
- **近期行情**可點擊自動更新列的品種名稱查看。系統從近一週找出最新已收盤分鐘，再顯示截至該分鐘的 24 小時買價。正式歷史缺少的分鐘可以顯示工作站暫報，底部以紫色標記。視窗每分鐘刷新，OANDA 正式行情入庫後，同分鐘整根改用正式資料。暫報只在讀取時合併，完整性檢查仍會追蹤正式缺口。
- **K 線圖**在近期行情、實時接收和回測詳情都使用白色陽線、黑色陰線。實時圖底部灰色標記代表補發。窄螢幕可拖動或縮放查看較早的行情。
- **實時數據**：讀接收端的狀態文件和 `data/live/`：每個來源和品種的連接燈、最後一根時間與距今、今日根數（實時／補發）與缺口、當前點差、今日收盤點差的中位與最大（換算成系統的「點」）、小數位是否與設置一致、時間不確定的根數；券商時差與時差歷史、EA 時鐘偏差、排隊與溢出、最近的拒收原因；到最後一根為止 2 小時的 M1 小圖（買價，灰色是補發根，下方是收盤點差）。接收端沒在跑時明確顯示「接收端未啟動」和啟動命令（這不算異常，總覽不提醒；只有接收端在跑而 EA 斷線、時間可能錯、有時間不確定的根、有未映射品種時才提醒）。小圖走 `/api/live/bars`，與回測的 K 線接口 `/api/bars` 分開。
- **策略庫**：全部策略一張表（代號與名稱、品種與週期、生命週期、凍結版本、格式檢查、最近校驗、篩選結論、生成流程狀態、最近回測），可排序、按生命週期過濾。點進去看規則單預覽（不可信內容，只當文本渲染）、參數表、格式檢查的問題、凍結歷史、校驗記錄、篩選記錄摘要、抽查報告（點開才讀）、這個策略的全部回測，以及 lint／verify／sample／freeze／screen／backtest 的命令；符合資格時可直接凍結手寫策略或將凍結版本加入影子管道。格式檢查是靜態的（不執行策略代碼），按文件改動時間緩存。
- **系統**：當前 git 提交、未提交改動、與本地記錄的遠端分支相比領先／落後（不聯網、不 fetch，用 `--no-optional-locks` 不搶 git 鎖）；`config/settings.yaml` 一覽（名字像密鑰、令牌、密碼的值隱去，`.env` 不讀）；保留段、驗證段使用記錄全文；平台啟動時間、監聽地址、Python 版本、Claude Code 版本、沙盒是否可用；規則單模板裡的「引擎統一行為」。
- **開發階段文件** `config/roadmap.yaml`（入庫）：9 個階段各一項（`stage`、`name`、`status` 為 `done`／`in_progress`／`not_started`、`note`、可選 `date`）。階段狀態變化時手動改這個文件；格式不對時總覽頁會報出來（`tests/test_console.py` 也校驗它）。
- **回測列表**：`runs/` 下每次回測一行，可排序、按策略／品種／段過濾；勾選 2–4 次進對比。保留段回測照常列出，但整行標紅並帶「保留段」標記。
- **單次回測**：三個分頁。
  - K 線複盤：點成交表某一行，圖跳到那筆；入場箭頭（藍＝多、橙＝空）、出場圓點（綠＝盈、紅＝虧），止損止盈虛線只畫在持倉期間，中途改單畫成階梯；右側列出這筆的全部欄位。上一筆／下一筆按鈕或鍵盤左右鍵，順序跟成交表當前的排序和篩選走。週期可切 M1–D1（默認回測的判定週期），價格可切買價／賣價／中間價（兩者記在網址裡，切換主題、刷新後保留）；拖動到邊緣自動續載。可疊加 SMA / EMA，在當前顯示的 K 線上計算；策略若聲明了默認疊加（如均線交叉的快慢線，按中間價算，與策略一致）會自動加上。
  - 統計：摘要、資金曲線與回撤、按出場原因／多空／年的分組表、運行參數、被拒指令。
  - 改參數重跑：預填這次的參數，改完點「運行」。後台調用 `python -m fx backtest`，同時最多 2 個，其餘排隊；完成後可打開新結果或與原結果對比。
- **策略篩選**：策略表列出凍結狀態、目前篩選規則的各門結論及最近篩選時間。可從策略詳情加入單筆任務，也可在篩選任務頁勾選策略批次加入佇列。任務列出凍結版本、排隊與執行時間、工作站和當前階段的已完成項數。系統按策略類別、行情來源授權、可用記憶體與工作站名額派工。家裡與辦公室的 Windows 工作站各設兩個篩選名額。調優會獨佔該站的研究名額，本機及低用量模式各限一項研究。來源授權限制上傳 M1 時，工作站使用已核對的行情快取。所有合資格工作站都在忙時，後續任務留在佇列等待。沒有工作站就緒時，自動選擇可以使用本機。指定工作站暫時不可用時，任務保留在佇列等待。平台重啟後恢復排隊中的任務，執行中的任務標為中斷。工作站的驗證結果未確認時，該版本會保留待確認狀態，避免重複動用驗證段。
- **工作站歷史資料**跟隨「歷史數據」的自動更新清單。加入品種後，研究服務每分鐘檢查一次，等主控有可用的正式行情，就依序同步到 `workstation_history.auto_sync_workers` 指定的家用站和辦公室站。移回離線會停止後續同步，保留舊檔。同步只涵蓋調參段、驗證段與所需暖機資料，排除保留段和工作站暫存報價。新增品種不會自動開放研究或啟動回測。
  - 在「歷史數據」點工作站的「研究行情對齊」狀態，可查看各品種的核對結果。只有本次訂閱的所有品種都與主控版本一致，且核對仍有效，才顯示「已對齊」。按「立即對齊」只核對該站目前可用的自動更新品種，任務排隊或進行中時不能重複提交。
  - 「策略篩選 → 歷史資料同步」沿用相同的核對規則和任務佇列，可另選工作站及品種。手動勾選「預先同步歷史資料」只核對一次，不更改訂閱。站點暫時離線會延後重試，另一台可繼續。
  - 主控將年度檔與增量合併後按研究區間切檔。工作站按內容雜湊比對，只傳缺少的檔案版本，存放於 `remote_root/cache`。原年度檔與舊批次不會被改寫。篩選及調優派工只讀取已核對的行情快取，缺檔時須由獨立同步補齊。
- **對比**：統計並排（不同的行加底色，較好綠、較差紅）、參數差異、資金曲線疊圖。
- **時間**：右上角切換「本地時間 / UTC」，默認本地時間；只改顯示，K 線一律按數據的 open_time 放置（H4/D1 以紐約 17:00 為日界）。
- **保留段**：平台不提供保留段。重跑的結束日期最晚是保留段起點（不含），前後端都會拒絕，也從不傳 `--holdout`；K 線接口不給保留段的行情，只有打開一次標了保留段的回測時，才給該回測區間之內的那部分。舊式保留段只能從命令行顯式運行；兩輪制家族的唯一正式二輪入口是 `screen-holdout`。
- 安全：只綁 127.0.0.1，只接受 Host 為 127.0.0.1／localhost 的請求；回測編號、品種、週期、策略代號、抽查報告名都過白名單，讀不到 `runs/`、`data/`、`strategies/` 之外的文件。`/api/status`、`/api/overview`、`/api/data`、`/api/data/quality`、`/api/live`、`/api/live/bars`、`/api/strategies`、`/api/system` 等查詢接口只讀；另有策略生成、收件庫、篩選、調優、影子及批次等明確寫入接口，並要求頁面令牌（包括重算質量統計的 `POST /api/data/quality`）。
- 策略的可選聲明（都不是策略協議的必填項）：類屬性 `title`（中文名）、`param_labels`、`indicator_labels`（中文標籤），方法 `chart_overlays()` 返回 `[{"kind": "sma"|"ema", "period": n, "price": "mid"|"display", "label": "…"}]`。
- **策略生成**：見上面「策略生成頁」。
- 代碼：`src/fx/web/`（`server.py` HTTP、`api.py` 數據接口、`console.py` 控制台的只讀接口與質量統計任務、`bars.py` K 線取數、`jobs.py` 重跑隊列、`static/` 前端：`app.css` 是全部設計變量與樣式，`js/common.js` 是外殼、路由與共用部件，每頁一個腳本）。K 線取數讀 `data/m1`（M1）和 `data/derived`（其他週期），所以導入數據後要先 `build-derived`。

### 第三方庫

| 庫 | 版本 | 來源 | 許可證 | sha256 |
|---|---|---|---|---|
| TradingView Lightweight Charts（standalone 生產版） | 4.2.3 | `https://unpkg.com/lightweight-charts@4.2.3/dist/lightweight-charts.standalone.production.js` | Apache-2.0（全文見同目錄 `lightweight-charts-LICENSE.txt`） | `c7dda807d662a95b3d257119ed315cec669e3bdf5aaece75c480a39307f23540` |

文件在 `src/fx/web/static/vendor/`，頁面不從網上加載任何東西。
# Windows 工作站資源政策

Windows worker 會讀取工作站專用安裝目錄的 `resource-policy.json` 作為預設政策。桌面客戶端的「啟用資源上限」可明確開啟或關閉限制，也可調整 CPU 百分比和記憶體上限。預設上限為 CPU 5% 和記憶體 1 GiB。設定套用到之後啟動的 Windows 工作程式。JSON 格式錯誤或無法套用 Windows 限制時，worker 會拒絕計算工作。

啟用後，worker 啟動計算前要求至少 8 GiB 可用實體記憶體與 4 GiB 可用提交量。Windows Job Object 套用設定的 CPU 與總記憶體上限，BLAS/OMP 數值執行緒限制為 1。影子運行、篩選及調優共用 runtime 路徑衍生的命名 mutex。ping 會回報政策和限制是否已套用。限制涵蓋 worker 子程序。

記憶體保留量在每次工作啟動前檢查。工作執行期間由 Job Object 持續執行設定的資源上限。無法讀取可用記憶體時，worker 會拒絕計算工作。
