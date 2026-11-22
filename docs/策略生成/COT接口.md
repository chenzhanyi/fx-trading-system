# 策略裡讀 CFTC COT 報告：`ctx.cot`

只給「來源想法的 COT 依賴已按資格清單逐鍵核准」的任務用。任務目錄裡會有 `COT_REQUIREMENTS.json`（核准契約）；沒有這個文件的任務不能用 `ctx.cot`，lint 會報 C09。
實現在 `src/fx/data/cot_context.py`（引擎外掛的唯讀包裝，不改 `src/fx/backtest/strategy.py` 的 `Context`，所以那裡看不到 `cot`）。

## 1. 宣告

在 `Strategy` 類上寫類屬性 `COT_REQUIREMENTS`，內容與 `COT_REQUIREMENTS.json` 的 `requirements` 列表**逐鍵完全相同**（每項的 `id`、`contract_code`、`report_type`、`category`、`series`、`fields`，有 `minimum_history_reports` 也照抄）。不增、不減、不改順序或欄位。

```python
class Strategy:
    COT_REQUIREMENTS = [
        {"id": "gold_noncommercial", "contract_code": "088691", "report_type": "legacy",
         "category": "noncommercial", "series": "futures_only", "fields": ["change_long", "change_short"]},
    ]
```

宣告與契約不同、或任務有契約卻沒宣告：加載就失敗，verify、抽查、凍結都過不了。

## 2. 讀取（只在 `on_bar` 裡）

- `ctx.cot.as_of(requirement_id)`：判定時刻之前已發布的最新一份報告。
- `ctx.cot.history(requirement_id, lookback_reports=N)`：判定時刻之前已發布的最近 N 份，舊的在前，N 為 1–520 的整數（建議放進 `DEFAULTS`／由契約的 `minimum_history_reports` 決定，不寫字面數字）。契約有 `minimum_history_reports` 時必須用 `history` 且 `N` 不少於它，`as_of` 不算數。

規則：

1. **每一次 `on_bar` 都要讀到契約裡的每一個 `id`**（不論這根是否下單、是否持倉）。少讀一個，本次回測直接報錯。
2. 時間由引擎按 `ctx.now` 綁定，不要也不能傳時間；發布時刻不早於判定時刻的報告拿不到。
3. 報告還不可用、或要求的欄位缺失時會拋出異常並終止回測；**不要用 try/except 吞掉**（吞掉也會因「沒讀到」而失敗）。
4. 只能查宣告過的 `id`；不得用品種推斷 CFTC 合約，不得用別的指標或文字替代 COT。

## 3. 報告對象的欄位

直接用屬性名讀（不用 `getattr`）：

| 契約欄位 | 屬性 |
| --- | --- |
| `long` / `short` / `net` / `open_interest` | 同名 |
| `spreading` | `spread` |
| `change_long` / `change_short` / `change_net` | 同名（與上一份報告之差，可能是 None） |
| `change_spreading` | `change_spread` |
| `pct_long` / `pct_short` / `pct_spreading` | 沒有屬性；按 100 × 持倉 / `open_interest` 自己算，取 1 位小數 |

另有 `report_date`（報告日，字符串）。只用契約 `fields` 列出的欄位做交易判斷。

## 4. 證據

引擎自動記下每次判定讀了哪些報告（發布時間、版本、數值），verify 要求兩次完整回測的 COT 使用摘要一致且覆蓋全部 `id`；抽查和凍結再按契約核對。策略不需要、也不能自己寫證據。不要 import `fx.data` 下的任何模塊（不在 import 白名單）。
