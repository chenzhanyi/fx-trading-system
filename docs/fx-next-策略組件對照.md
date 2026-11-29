# fx-next 策略組件對照台帳

> 狀態：盤點快照，非本機 runtime 的 YAML 全面支援承諾。本機轉接器目前只接受一個嚴格限定的 SMA5/20 黃金樣本 profile。上游有某項能力、或本機 Python 引擎能表達近似邏輯，都不代表轉接器已映射。

## 盤點口徑與樣本數

上游 checkout `/tmp/fx-next-review.SgCvZU/fx-next-main` 中有 15 份 `tests/golden/cases/*/rule.yaml` 和 22 份 `worker/fxworker/fpprobe_data/rules/*.yaml`；按檔案內容 SHA-256 去重後是 22 份不同 YAML（worker 包含 15 份 golden 的副本，另有 7 份）。另加雙引擎產物內兩份實際規則 YAML，這次檢視共 24 份不同來源規則。樣本不等同元件數：一份規則可含多個 feature、expression、entry、stop、exit 和版本覆寫。

golden 比較報告列 68 個新舊引擎回歸樣本（15 合成、53 真實、47 個不同真實規則家族）、381 個版本×成本檔次，交易 5,387 對 5,387，報告結果全一致。這些是**上游新舊引擎**比較，不能當成本機引擎 parity 證據；真實 golden 規則只存相對路徑與 hash，未把原始 YAML 放入 checkout。

雙引擎個案來源為同一份 EURUSD H1 SMA8/21 中文原文，並使用同一份合成 M1 行情。fx-next 三日基準 29 筆、本機生成 Python 策略預設成本 28 筆、同一 Python 策略使用 fx-next 正常成本撮合 29 筆；逐筆比較另記錄 27 筆共通交易中出入場價、時間、原因、成本與淨 R 相符，兩邊各有 2 筆獨有紀錄。這不是將兩份 YAML 直接餵給同一個本機 YAML adapter 後逐筆比較：本機 `scripts/import_fx_next_strategy.py` profile 是 SMA5/20，會拒絕 SMA8/21 規則。文件中的本機映射與差異只按 importer、本機策略/引擎及上述逐筆證據描述。

兩份實際 YAML 的來源及 hash：

| 來源 | 內容識別 | SHA-256 | 備註 |
|---|---|---|---|
| `同源MD雙引擎/fx-next/A2覆核登記規則/RULE-54140DE812EA.reviewed-frozen.yaml` | family `EURUSD_H1_SMA_8_21`；BASE；SMA8/21；三日持倉 | `3c9eabae6ffcda0a5d70e27bc8b489a7dcc6012cb21aa6c79503b55c3e60f81d` | 登記規則的隔離執行副本，只把 draft 狀態改 frozen；不等於正式規則庫已凍結。 |
| `同源MD雙引擎/fx-next/官方CONF/CONF_EURUSD_H1_SMA_8_21.yaml` | family `CONF_EURUSD_H1_SMA_8_21`；BASE×C0/C1×H2；SMA8/21 | `77d288bf595954280362d35108f8aea24163e34ca16a54dc9750c796804a2d7a` | 官方補定義確認版；增加 rearm、每日上限、入場窗口、C 成本止損軸、H2 十日持倉等設定，並非作者原文基準的等價 YAML。 |

## 能力目錄

官方 API `api.engine.capabilities()` 匯出 T144-1、6 類 116 項；`content_hash=19a5b9968e85dd660420d4fca46dd98cd1c3202c0110e2e7f51895de56ca9791`，`code_hash=51c489a897df288d3e73ae1a3ddf30ddf146bb6da2429b663cbeb1134f1d094d`。官方前端透過 `api.engine.component_catalog()` 取得 11 類、156 項組件，涵蓋 15 項價格行為概念，以及過濾、時段、限制與持倉組件。CSV 保留來源、組件依賴與互斥條件。

- 主入口：[fx-next-官方組件庫.csv](fx-next-官方組件庫.csv)
- API 能力名稱清單：[fx-next-上游能力清單.csv](fx-next-上游能力清單.csv)

## 本機實際映射範圍

本機轉接器：[src/fx/external/fx_next_import.py](../src/fx/external/fx_next_import.py)（[scripts/import_fx_next_strategy.py](../scripts/import_fx_next_strategy.py) 為命令列薄殼）；產出策略只能在 fx-next 相容後端 [src/fx/external/fx_next_fill.py](../src/fx/external/fx_next_fill.py) 執行。其 `EXPECTED_RULE` 精確限定 `GOLDEN_SYNTH_H1_SMA` 結構：H1 bars、SMA5/SMA20、ATR14、close_confirm crossed_above/below、ATR×1.5 stop、2R target、三個 NY 交易日及單一 BASE 版本。它只容許格式和審核 metadata 變動；不是可通用匯入上游 116 項能力的 adapter。

本機已落地的對應：

| YAML 組件 | 本機實作位置 | 證據／邊界 |
|---|---|---|
| H1 bars、SMA、ATR | importer 產生策略引用 `fx.indicators.sma/atr`；[fx/indicators.py](../src/fx/indicators.py)、[backtest/engine.py](../src/fx/backtest/engine.py) | 僅 profile 所需 H1 Bid OHLC 路徑。Importer 對 SMA/ATR 算法和欄位作固定映射；不能外推到其他週期、指標或參數族。 |
| alias 與 crossed 表達式 | importer 將 `f5/s20` 映到本機 `fast/slow`，用當根和前根原值判交叉 | 證據是 importer 的 canonical profile；實際策略指標名為 `fast/slow`。上游 alias `fast/slow` 本身是引用標籤，需看 `features` 定義才知道各自 SMA 長度。 |
| close_confirm | importer 的 H1 close callback，回傳 `Open`；本機 `backtest/engine.py` 於後續分鐘執行 | 只映射這個 H1 進場方式。stop/limit/bar order 等其他 entry type 不在 importer profile。 |
| ATR 倍數止損及 R 目標 | importer 把 ATR 倍數換成價格距離，回傳 `RelativeOpen(stop_distance, target_distance)`；[external/fx_next_fill.py](../src/fx/external/fx_next_fill.py) | 只在 fx-next 相容後端（`run_fx_next_backtest`）於實際成交價上錨定價位，本機引擎不接受；不按 tick 取整。來源與本機的成本/價格捨入不能因此視為一致。 |
| NY 日界、週末持倉與最長持倉 | importer 策略的 NY 17:00 日標籤、跨週末持倉與 max-days 計算 | 本機按 H1 callback 評估最長持倉，來源在精確 NY 邊界安排到期出場，觸發時刻不同。 |
| 單一凍結規則 shape、版本 | importer shape validator、版本 axes 檢查 | BASE 單一軸 profile 被接受；CONF 的 C/H 多軸、額外欄位及 SMA8/21 均不屬此 canonical profile。 |

## 組件族群台帳

「上游樣本證據」指 YAML 內看得到該構造；「本機已映射」只指 importer 的受限 profile。標示「已存在待映射」表示有本機相關原語或實作可查，不代表已完成語義對齊；「尚未證實」表示沒有本機端到端實例或完整行為證據。

| 組件族 | 上游樣本證據 | 本機對照 | 狀態 |
|---|---|---|---|
| bars、SMA/ATR、別名引用、交叉表達式 | golden/worker `synth_h1_sma_eurusd`、`synth_m15_t261_eurusd`；實際 `RULE-54140…` 和 `CONF_EURUSD_H1_SMA_8_21` | 本機 importer 只映 H1 SMA5/20、ATR14、`crossed_above/below`；`features` alias 會依明確 feature 定義接線 | **已映射：僅 SMA5/20 profile。** SMA8/21 是上游實際 YAML 配置，本機 importer 會拒絕。別名 `fast/slow` 不代表 5/20 或 8/21，長度在 feature 宣告。 |
| indicator 家族（EMA、Force、Keltner、VWAP、SAR、SuperTrend、BB/BBW、linreg、RC、SD 等） | `synth_t268_ind_*`、`synth_m15_t261_eurusd`、worker `fpdet_*.yaml` | importer 對受限 profile 以外只作診斷；本機 `fx.indicators` 的存在不代表已實現相同欄位、方法或數據來源 | **尚未證實 adapter 映射。** 先以官方 CSV 原名核對本機原語，再做每族 fixture。 |
| entry 類型與表達式 | `close_confirm`、`stop_order`、`bar_stop_order` 見 golden synth；複雜條件有跨 feature 比較、布林組合 | 只映 `close_confirm` + crossover。其他入場及 filter 不接受為 canonical importer profile | **已映射部分；其他已存在待映射/尚未證實。** 上游 golden 全一致是上游引擎間結果，不是本機證據。 |
| stop/exit | `atr_multiple`、`target_r` 普遍出現；另有 partial、trailing、target_atr、condition、stop_close_confirm、trailing_line 等 | 本機映 `atr_multiple` + `target_r`，以成交價錨定距離；本機引擎有一般 stop/target，但其他 YAML exits 沒有 importer mapping | **已映射部分；其餘待映射。** 本機預設模式有分批平倉（Close.fraction）和修改止損（Modify）；fx-next 撮合模式明確拒絕這兩種指令。 |
| concept、pivot、結構參考 | `synth_t268_concepts_pivots_s5_eurusd` | 本機 importer 不解析 concept registry | **尚未證實。** |
| 多週期與 W1/MN1 | `synth_t268_w1_eurusd`、D1 bar-stop 樣本 | 本機 importer 僅 H1 profile；本機 `src/fx/data/resample.py` 的 `TIMEFRAMES` 明列 M5/M15/H1/H4/D1，未含 W1/MN1 | **已證實本機 resample 缺口；adapter 亦未映射。** 這是該資料週期介面的明確限制，不代表整個專案其他核心都缺功能，也不把上游 W1 樣本算成本機支援。 |
| 持倉管理（金字塔、SAR、evaluate gate、多持倉） | `synth_t268_pyramid_own/unified`、`synth_t268_sar`；position/evaluate_gate 見上游目錄 | importer profile 不接受 `position` 或多倉/加倉結構。本機回測引擎持倉狀態為單一 `self.pos`，一次只維護一倉 | **已證實本機引擎單一持倉限制；其餘組件尚未映射。** 金字塔加倉與多筆獨立持倉不是同一語義；未映射的 evaluate_gate 不視作缺核心。 |
| 版本覆寫 | golden 規則有 `versions.axes`；實際 A2 規則 BASE；CONF 增加 C0/C1、H2 | importer 精確允許單一 BASE 軸。CONF 的覆寫需要逐項翻譯並驗收 | **已映射：單一 BASE。** C/H 多軸、成本/holding/entry path 覆寫均未映射。 |
| 時間限制、rearm、每日進場限制 | 官方 CONF 加入 `entry.rearm: never`、`active_from/until`、`max_entries_per_day`；官方目錄另含 time/limit | 本機 profile 不接受這些新增 rule keys；本機策略另有日曆邏輯，但不等於相同欄位語義 | **尚未映射。** 確認版新增設定是系統預設，不能當作者原意或三日 BASE 的等價回測。 |

## 已核實語義差異

1. **SMA8/21 是設定值，`fast/slow` 是 feature alias。** A2 YAML 和官方 CONF 都把 `fast` 定義成 SMA length 8、`slow` 定義成 length 21，條件用 alias 做 `crossed_above/below(fast, slow)`。本機 importer canonical profile 則固定 SMA5/20、`f5/s20`；不可將名稱硬編為週期，也不可把 8/21 誤登記為已支援。兩份 8/21 實際 YAML 的 SHA 已列於上表。
2. **週日出現的再評估來自來源引擎的每分鐘平倉後檢查。** A2 診斷 `2020-02-23T2211Z-diagnostic.md` 記錄：前一空單於 22:10Z 止損，22:11Z runner 空倉後重新評估 `close_confirm`；週日 H1 尚未收盤，因此重用最近已收盤的週五 H1 SMA8/21 向上交叉，並於下一個 M1 開盤入多。這是「空倉後按分鐘重新評估、沿用最近已收市 H1 訊號」的來源語義。本機生成策略只在 H1 callback 判訊號，故不會在週日 22:11Z 以同一方式重觸發。此差異亦在逐筆比較中觀察到一筆來源獨有多單；不是 `evaluate_gate` 的每週一排程問題。
3. **策略結果不是同規則回測的直接排名。** 本機生成 Python 與 fx-next 三日 BASE 在多項成交上接近，但總筆數、獨有交易及價格/出場時間仍不同；本機未把 SMA8/21 YAML 經 adapter 轉入，故不得把該比較稱為 adapter 對實際 CONF 的 parity。
4. **官方 CONF 改了規則。** CONF 加了 rearm、每天最多一次、窗口、C 成本止損及 H2 十日持倉。其 22/17 筆與三日 BASE 29 筆是不同配置，只作生成差異證據，不能作同規則績效差或本機支援證明。

## 建議優先補齊

1. 保持 importer 明確回報 8/21 YAML 的 feature、版本軸及新增時間/limit 欄位不在 profile；若擴範圍，先做精確映射設計，不放寬成只按 alias 名猜測。
2. 若要支援本個案，先讓 bars、SMA、ATR、交叉條件與成交價錨定的止損止盈按 YAML 的別名和參數組合，再處理來源的每分鐘空倉再評估語義；加測週五收盤訊號、週日重新開市、止損後重入三段序列。
3. 後續每新增一族，留下輸入 YAML hash、feature alias graph、normalized local strategy、逐筆差異分類。單看同名組件或上游能力目錄不算映射驗收。
4. 對其他上游能力先依主入口 CSV 分為「本機已映射」「本機有原語待映射」「無本機實證」；不要因未映射標成缺核心，也不要把本機通用 Python 可編碼等同 YAML adapter 支援。

## 來源索引

- 上游樣本：`/tmp/fx-next-review.SgCvZU/fx-next-main/tests/golden/cases/*/rule.yaml`、`worker/fxworker/fpprobe_data/rules/*.yaml`；上游新舊比較：`tests/golden/引擎對照結果.md`。
- 雙引擎個案：`同源MD雙引擎/對照報告.md`（[開啟本次實驗報告](</Users/mac/.codex/visualizations/2026/11/28/01a222a9-b5d4-7b80-b315-173473f87352/同源MD雙引擎/對照報告.md>)）、`fx-next/README.md`、`fx-next/run-manifest.json`；週日逐筆診斷：`fx-next/A2覆核登記規則/2020-02-23T2211Z-diagnostic.md` 及 JSON。
- 本機 importer：`scripts/import_fx_next_strategy.py`；本機策略/引擎原語：`src/fx/indicators.py`、`src/fx/backtest/strategy.py`、`src/fx/backtest/engine.py`、`src/fx/data/resample.py`。
- 上游官方目錄：[fx-next-官方組件庫.csv](fx-next-官方組件庫.csv)，API 名稱清單：[fx-next-上游能力清單.csv](fx-next-上游能力清單.csv)。
