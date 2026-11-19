# COT 示範標的與作者適用範圍核對（2026-11-20）

本報告逐鍵區分影片示範市場、原始 `core/方法適用品種` 與可用的 COT 組成貨幣合約代碼候選。原 187 筆 eligibility manifest 未更動，仍須照原簽核狀態處理。

## 結果

- 共核對 187 筆；187 筆文字明確把範圍寫成主要外匯／交叉盤／黃金等廣範圍，或 variant 明文承接 I01。
- 作者文字範圍明確包含本機 EURUSD 候選：187 筆；明確包含 XAUUSD 候選：27 筆。這表示不可只因 demo pair 不同而直接判定方法不適用。
- 對示範標的的 COT hint 所列市場，逐鍵列出是否存在目前八市場 contract-code candidate；這只代表可接資料代碼候選，不證明資料新鮮度或策略完整資格。
- 作者範圍候選不代表可把來源 demo symbol 改寫成其他 symbol。價格市場支援、時間覆蓋、資料品質與策略條件需另行確認。

## 當期 %OI

作者工具 `% of OI-Noncommercial-Long/Short (All)` 已核對 8 週、16 格並獨立重算 16 格；公式為 `100 * noncommercial long or short / Open Interest (All)`，四捨五入顯示一位小數。該證據只適用當期 %OI 欄，未定義 52 週相對位置或 range 標籤。見 [逐格核對](COT作者工具當期百分比核對-2026-11-20.json)。

## 逐鍵清單

| Key | Demo 標的 | 作者範圍原文 | 承接範圍 | 本機範圍候選 | COT hint→contract code | Demo 價格支援 |
|---|---|---|---|---|---|---|
| -EmyT5j6rbg:I01 | NZD/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 NZD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, NZD:112741 | unsupported_price_symbol |
| 08aFw0G70N8:I01 | EUR/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741 | configured_price_symbol |
| 09mJc3VJeEg:I01 | NZD/CHF（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 NZD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, NZD:112741 | unsupported_price_symbol |
| 0RymrEfOpk4:I01 | EUR/GBP（实盘持仓中的1:3空单复盘与二次入场规划，见 E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/GBP，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, GBP:096742 | unsupported_price_symbol |
| 0RymrEfOpk4:I02 | EUR/GBP（E004、E005） | 同I01（EUR/GBP及主要货币对，见 E004、E005） | inherits_I01_scope | EURUSD | EUR:099741, GBP:096742 | unsupported_price_symbol |
| 0VRXZcfnn9o:I01 | GBP/CHF（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, GBP:096742 | unsupported_price_symbol |
| 1nkGovjmtZw:I01 | EUR/AUD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/AUD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, EUR:099741, GOLD:088691 | unsupported_price_symbol |
| 1q2OhsZVCBU:I01 | XAU/USD (Gold)（E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（本片演示 Gold / XAUUSD，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| 2-C4q4z0-u0:I01 | AUD/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 AUD/USD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741 | unsupported_price_symbol |
| 2OCDDA3WFS0:I01 | GBP/AUD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/AUD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, GBP:096742 | unsupported_price_symbol |
| 2P3Q03iE7xM:I01 | NZD/JPY（OANDA 图表与 COT 面板完整演示，见 E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 NZD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741, NZD:112741 | unsupported_price_symbol |
| 2Zwu8S-Iy60:I01 | CHF/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CHF/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, JPY:097741 | unsupported_price_symbol |
| 3Q78D4qexCA:I01 | EUR/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741 | configured_price_symbol |
| 3TOFss0zypw:I01 | GBP/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 GBP/USD，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742 | unsupported_price_symbol |
| 3Wh63ytxRYI:I01 | EUR/CAD（E001—E005） | 所有外汇货币对与黄金（本片以刚刚止盈3R的 EUR/CAD 实盘交易为例，见 E001—E004） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | unsupported_price_symbol |
| 3Wh63ytxRYI:I02 | EUR/CAD（E004、E005） | 同I01（EUR/CAD等，见 E004、E005） | inherits_I01_scope | EURUSD, XAUUSD | EUR:099741, GOLD:088691 | unsupported_price_symbol |
| 3vgJzqvk7XQ:I01 | CHF/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CHF/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, JPY:097741 | unsupported_price_symbol |
| 4MQXG_muX0I:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | GOLD:088691, JPY:097741 | unsupported_price_symbol |
| 4_zVygQfzj4:I01 | EUR/USD（连续两笔回踩日线10—20 EMA夹层后在1小时图突破前高、双双命中1:3止盈的回放案例，见 E003—E007） | 拥有CFTC COT数据的主要外汇货币对（本片全程以 EUR/USD 演示，见 E003—E007） | explicit_broad_scope | EURUSD | EUR:099741 | configured_price_symbol |
| 4aFSbKqCcoY:I01 | GBP/CHF（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, GBP:096742 | unsupported_price_symbol |
| 51DO6wKV7fQ:I01 | EUR/GBP（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/GBP，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, GBP:096742 | unsupported_price_symbol |
| 546IB6Yoqxo:I01 | EUR/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, EUR:099741 | unsupported_price_symbol |
| 5MIgX5P5tU4:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| 6-XL-TbC15w:I01 | CAD/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CAD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, JPY:097741 | unsupported_price_symbol |
| 6hC-sUx_2fk:I01 | XAU/USD (Gold)（E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（本片演示 XAU/USD，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| 7kpy7Rh3bOI:I01 | NZD/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 NZD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741, NZD:112741 | unsupported_price_symbol |
| 7s-xAuc0wac:I01 | GBP/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742, JPY:097741 | unsupported_price_symbol |
| 8_8wWPAA3Bo:I01 | USD/CHF（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741 | unsupported_price_symbol |
| 8i79bRQEEfc:I01 | XAU/USD (Gold)（E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（本片演示 XAU/USD，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| 8wfoKR-6fw0:I01 | EUR/USD（E001—E005） | 主要外汇货币对（本片演示 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | 無可映射 hint | configured_price_symbol |
| 8wfoKR-6fw0:I02 | EUR/USD（E001—E005） | 同I01（EUR/USD等，见 E001—E005） | inherits_I01_scope | EURUSD | 無可映射 hint | configured_price_symbol |
| 8y8jHXKVXPg:I01 | Gold / XAUUSD（E001—E005） | 黄金（XAU/USD）及拥有CFTC COT与散户情绪数据的主要外汇品种（本片演示 Gold，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| 8y8jHXKVXPg:I02 | Gold / XAUUSD（E001—E005） | 同I01（Gold / XAUUSD，见 E001—E005） | inherits_I01_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| 92v8xI9Fuu8:I01 | GBP/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742, JPY:097741 | unsupported_price_symbol |
| 9ax10lXqcHk:I01 | EUR/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, EUR:099741, GOLD:088691 | unsupported_price_symbol |
| 9m-y9_vZT1A:I01 | GBP/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 GBP/USD，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742 | unsupported_price_symbol |
| 9m-y9_vZT1A:I02 | GBP/USD（作者刚刚验证兑现的前一笔空单，见 E001、E003） | 同I01（GBP/USD等，见 E001、E003） | inherits_I01_scope | EURUSD | GBP:096742 | unsupported_price_symbol |
| 9stiYwpVJts:I01 | EUR/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, GOLD:088691, JPY:097741 | unsupported_price_symbol |
| AIZUz7QoSsk:I01 | EUR/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, EUR:099741, GOLD:088691 | unsupported_price_symbol |
| BV6NgbicamE:I01 | GBP/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 GBP/USD，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742 | unsupported_price_symbol |
| C4vQJjqm54w:I01 | USD/CAD（E001—E005） | 主要与交叉货币对（本片演示 USD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741 | unsupported_price_symbol |
| CCAVV7eoSEI:I01 | GBP/JPY（E001—E006） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/JPY，见 E001—E006） | explicit_broad_scope | EURUSD | GBP:096742, GOLD:088691, JPY:097741 | unsupported_price_symbol |
| CEm3c28MGFg:I01 | XAU/USD (Gold)（E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（本片演示 XAU/USD，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| CGisWRRbfzQ:I01 | EUR/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, EUR:099741 | unsupported_price_symbol |
| CRFgXh-g_2U:I01 | USD/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 USD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741 | unsupported_price_symbol |
| D5ETrJbAhXA:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| D7vM8WHA1So:I01 | USD/CHF（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741 | unsupported_price_symbol |
| D_Q-7_6oQ3g:I01 | EUR/NZD（含刚刚止盈的1:3多单复盘与反手做空规划，见 E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/NZD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, NZD:112741 | unsupported_price_symbol |
| Dy1hk_NXwfs:I01 | EUR/USD（E001—E005） | 所有拥有CFTC COT数据的主要外汇货币对、交叉盘及黄金（本片以 EUR/USD 实盘历史完整演示，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | EUR:099741, GOLD:088691 | configured_price_symbol |
| ES6H5gn5Zqk:I01 | CAD/CHF（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CAD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, CHF:092741, GOLD:088691 | unsupported_price_symbol |
| ES6H5gn5Zqk:I02 | CAD/CHF（周线图M形态回抽颈线后顺势跌破前低回顾，见 E002） | 同I01（本片回顾了 CAD/CHF 周线图此前走出的这一完整两阶段行情，见 E002） | inherits_I01_scope | EURUSD | CAD:090741, CHF:092741, GOLD:088691 | unsupported_price_symbol |
| FRs5ePOdeZ8:I01 | USD/CHF（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741 | unsupported_price_symbol |
| G8JMeGfqlno:I01 | AUD/CHF（E001—E005） | 外汇主要与交叉货币对（本片演示 AUD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | 無可映射 hint | unsupported_price_symbol |
| GManxW_8rA0:I01 | USD/CHF（E001—E004） | 主要与交叉货币对（本片演示 USD/CHF，见 E001—E004） | explicit_broad_scope | EURUSD | CHF:092741 | unsupported_price_symbol |
| Gl1g1iYlVKQ:I01 | GBP/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 GBP/USD，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742 | unsupported_price_symbol |
| H4pl_u5zD24:I01 | EUR/USD（E001—E006） | 拥有CFTC COT数据的主要外汇货币对（本片演示 EUR/USD，见 E001—E006） | explicit_broad_scope | EURUSD | EUR:099741, GBP:096742, GOLD:088691 | configured_price_symbol |
| HNoE6yywi50:I01 | EUR/USD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, GOLD:088691 | configured_price_symbol |
| HVNaAb7cbEQ:I01 | EUR/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, JPY:097741 | unsupported_price_symbol |
| HZkCVnHaIL0:I01 | GBP/AUD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/AUD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, GBP:096742 | unsupported_price_symbol |
| Ht74f_6AzQc:I01 | EUR/NZD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/NZD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, GOLD:088691, NZD:112741 | unsupported_price_symbol |
| II-QTxRLTps:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| Ig215mikdu0:I01 | Gold / XAUUSD（E001—E005） | 黄金（XAU/USD）及拥有CFTC COT与散户情绪数据的主要外汇品种（本片演示 Gold / XAUUSD，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| Ii-PfiSYh3o:I01 | USD/CHF（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, GOLD:088691 | unsupported_price_symbol |
| JHYuuePxZ0c:I01 | AUD/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 AUD/USD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741 | unsupported_price_symbol |
| JIOojHmokVo:I01 | GBP/AUD（E001、E002） | 拥有CFTC COT数据的所有主要与交叉货币对（本片第一部分演示 GBP/AUD，见 E001、E002） | explicit_broad_scope | EURUSD | AUD:232741, GBP:096742 | unsupported_price_symbol |
| JIOojHmokVo:I02 | EUR/NZD（E003—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片第二部分演示 EUR/NZD，见 E003—E005） | explicit_broad_scope | EURUSD | EUR:099741, NZD:112741 | unsupported_price_symbol |
| JLkD--GttdE:I01 | GBP/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742, JPY:097741 | unsupported_price_symbol |
| KBcirGaLsyg:I01 | XAU/USD (Gold)（E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（本片演示 XAU/USD，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| KXfnN0LHx1I:I01 | GBP/USD（E001—E005） | 主要外汇货币对（本片演示 GBP/USD，见 E001—E005） | explicit_broad_scope | EURUSD | 無可映射 hint | unsupported_price_symbol |
| KXfnN0LHx1I:I02 | GBP/USD（E001、E003） | 同I01（GBP/USD等，见 E001、E003） | inherits_I01_scope | EURUSD | 無可映射 hint | unsupported_price_symbol |
| KuipkIf-8DM:I01 | NZD/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 NZD/USD，见 E001—E005） | explicit_broad_scope | EURUSD | NZD:112741 | unsupported_price_symbol |
| LDCi9Mr34U4:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| Lg6r-6IY0L0:I01 | USD/CHF（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741 | unsupported_price_symbol |
| MH6XTqElh0M:I01 | CHF/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CHF/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, JPY:097741 | unsupported_price_symbol |
| McqTlaVGOL4:I01 | USD/CAD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741 | unsupported_price_symbol |
| MfKxfD4hIW4:I01 | CHF/JPY（E001—E006） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CHF/JPY，见 E001—E006） | explicit_broad_scope | EURUSD | CHF:092741, JPY:097741 | unsupported_price_symbol |
| Mh-Carmaa1Q:I01 | CHF/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CHF/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, JPY:097741 | unsupported_price_symbol |
| OQATCEYG1gA:I01 | GBP/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742, JPY:097741 | unsupported_price_symbol |
| OQzzinOtoxY:I01 | EUR/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741 | configured_price_symbol |
| OlABykyTGhQ:I01 | AUD/NZD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 AUD/NZD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, NZD:112741 | unsupported_price_symbol |
| PQe26_IbYjo:I01 | Gold / XAUUSD（E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（本片演示 Gold / XAUUSD，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| Pom_8BiQU1g:I01 | CHF/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CHF/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, JPY:097741 | unsupported_price_symbol |
| PoqJHmdkoK0:I01 | USD/CAD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741 | unsupported_price_symbol |
| QzqP3DgMhgU:I01 | USD/CHF（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, CHF:092741, GBP:096742 | unsupported_price_symbol |
| R1-vEPq42O8:I01 | CAD/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CAD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, JPY:097741 | unsupported_price_symbol |
| R8hzioLvs3s:I01 | EUR/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, JPY:097741 | unsupported_price_symbol |
| R8hzioLvs3s:I02 | EUR/JPY（E003、E004） | 同I01（EUR/JPY等，见 E003、E004） | inherits_I01_scope | EURUSD | EUR:099741, JPY:097741 | unsupported_price_symbol |
| RH8nlMYqtEo:I01 | GBP/NZD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/NZD，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742, NZD:112741 | unsupported_price_symbol |
| RTGgZwwhx9I:I01 | USD/JPY（E001—E006） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E006） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| Rfudiq_mzOw:I01 | AUD/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 AUD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, CAD:090741 | unsupported_price_symbol |
| Rz3-M53FYCM:I01 | Gold / XAUUSD（E001—E003） | 黄金（XAU/USD）及主要外汇货币对（本片演示 Gold，见 E001—E003） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| Rz3-M53FYCM:I02 | CAD/CHF（并联动对比 USD/CAD，见 E004、E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CAD/CHF，见 E004、E005） | explicit_broad_scope | EURUSD | CAD:090741, CHF:092741, GOLD:088691 | multi_instrument_scope |
| S0p9d3K468M:I01 | AUD/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 AUD/USD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741 | unsupported_price_symbol |
| TNaYVvI3zJo:I01 | AUD/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 AUD/USD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741 | unsupported_price_symbol |
| Tgq7bh2tQnw:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| UBETt3Bc8S4:I01 | AUD/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 AUD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, CAD:090741 | unsupported_price_symbol |
| Ub6pX4DF1qw:I01 | AUD/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 AUD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, CAD:090741 | unsupported_price_symbol |
| Uee_fswCHqs:I01 | EUR/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, EUR:099741 | unsupported_price_symbol |
| UxRkxjd7X-0:I01 | NZD/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 NZD/USD，见 E001—E005） | explicit_broad_scope | EURUSD | NZD:112741 | unsupported_price_symbol |
| VMEyKWv8BDo:I01 | AUD/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 AUD/USD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741 | unsupported_price_symbol |
| VjG0bAmxc-4:I01 | GBP/USD（E001—E006） | 拥有CFTC COT数据与散户持仓情绪数据（如Myfxbook Community Outlook / IG Client Sentiment）的主要外汇货币对（本片演示 GBP/USD，见 E001—E006） | explicit_broad_scope | EURUSD | GBP:096742 | unsupported_price_symbol |
| Vsss8GRuxJU:I01 | USD/CAD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741 | unsupported_price_symbol |
| W5ko_zcvYJg:I01 | EUR/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, JPY:097741 | unsupported_price_symbol |
| WoJ37UiWDRE:I01 | USD/CAD（E001—E005） | 主要与交叉货币对（特别针对 USD/CAD 等以美元为基础货币的直盘给出了COT反转规则，见 E001、E004） | explicit_broad_scope | EURUSD | CAD:090741, CHF:092741, JPY:097741 | unsupported_price_symbol |
| XX29-ObzZtI:I01 | GBP/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, GBP:096742 | unsupported_price_symbol |
| Xsh-asU6y0E:I01 | GBP/CHF（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, GBP:096742 | unsupported_price_symbol |
| Xt3I9WVFCaQ:I01 | EUR/GBP（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/GBP，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, GBP:096742 | unsupported_price_symbol |
| Xt3I9WVFCaQ:I02 | EUR/GBP（E001—E005） | 同I01（EUR/GBP等，见 E001—E005） | inherits_I01_scope | EURUSD | EUR:099741, GBP:096742 | unsupported_price_symbol |
| Xz8Wh0nnLsU:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | GOLD:088691, JPY:097741 | unsupported_price_symbol |
| YPXbibpeUsk:I01 | EUR/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741 | configured_price_symbol |
| YuRWewO-c_o:I02 | USD、EUR、JPY、AUD、NZD、CAD、ZAR、XAU/USD（Gold）、XAG/USD（Silver）、US Oil、S&P 500、US30（E005—E007） | 同I01（外汇直盘与交叉盘、黄金、原油、股指，见 E002、E005—E007） | inherits_I01_scope | EURUSD, XAUUSD | CAD:090741, GOLD:088691, JPY:097741 | multi_instrument_scope |
| Z_YwyAUtYQk:I01 | AUD/JPY（E001—E006） | 拥有CFTC期货COT数据的8大主要货币合成的28个主要与交叉货币对（本片演示 AUD/JPY，见 E001、E005） | explicit_broad_scope | EURUSD | AUD:232741, JPY:097741 | unsupported_price_symbol |
| ZjxSZHCGkaM:I01 | EUR/CHF（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, EUR:099741 | unsupported_price_symbol |
| ZzGWYZIgDmI:I01 | EUR/NZD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/NZD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, NZD:112741 | unsupported_price_symbol |
| aCIuXJxE_XM:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| aHVlLAZi6_Q:I01 | EUR/GBP（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/GBP，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, GBP:096742 | unsupported_price_symbol |
| apRZPnktD-E:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| aqgegmtpWDE:I01 | XAU/USD (Gold)（E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（本片演示 XAU/USD，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| auf1sEcutHg:I01 | CHF/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CHF/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, JPY:097741 | unsupported_price_symbol |
| b4XtsGxQCJg:I01 | EUR/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, JPY:097741 | unsupported_price_symbol |
| bCtXonliiaI:I01 | XAU/USD (Gold)（E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（本片演示 XAU/USD，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| bZl1S3Lu8qc:I01 | NZD/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 NZD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741, NZD:112741 | unsupported_price_symbol |
| bsHeXq0Lm88:I01 | GBP/CHF（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, GBP:096742, GOLD:088691 | unsupported_price_symbol |
| cR-2EMNtJPw:I01 | EUR/USD（E004—E006） | 所有拥有CFTC COT数据的主要与交叉外汇品种（本片以 EUR/USD 实盘图表全程演示，见 E004—E006） | explicit_broad_scope | EURUSD | EUR:099741 | configured_price_symbol |
| cV7jNJ9pOAw:I01 | EUR/USD（E001—E003） | 拥有CFTC COT数据的主要外汇货币对（本片演示 EUR/USD，见 E001—E003） | explicit_broad_scope | EURUSD | EUR:099741, GOLD:088691 | configured_price_symbol |
| ds4mihQ2AGM:I01 | EUR/CHF（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, EUR:099741, GOLD:088691 | unsupported_price_symbol |
| eaG69IIQ5rU:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| fVhB5itb3N8:I01 | XAU/USD（Gold 黄金，见 E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| fvaLx_OSGJM:I01 | USD/CHF（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741 | unsupported_price_symbol |
| gEjV76RQAZI:I01 | USD/CAD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741 | unsupported_price_symbol |
| hHDOFJgdexE:I01 | GBP/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 GBP/USD，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742, GOLD:088691 | unsupported_price_symbol |
| hJY5rU1otSI:I01 | EUR/USD（E001—E006） | 主要外汇货币对（本片演示 EUR/USD，见 E001—E006） | explicit_broad_scope | EURUSD | 無可映射 hint | configured_price_symbol |
| i0obul0-TtM:I01 | XAU/USD（Gold 黄金，见 E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| iOKisx9xf0c:I01 | GBP/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, GBP:096742 | unsupported_price_symbol |
| iUI8WaMdFEw:I01 | CAD/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CAD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, JPY:097741 | unsupported_price_symbol |
| iaJPcxRQoiI:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| iieiBm4PyyU:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| jINlXagXlOk:I01 | EUR/USD（E001—E005） | 主要外汇货币对（本片演示全球交易量最大的 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741 | configured_price_symbol |
| jNwl1bhSqO8:I01 | XAU/USD（Gold 黄金，见 E001—E006） | 黄金（XAU/USD）及主要外汇品种（E001—E006） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| k8RDNt8NoTI:I01 | XAU/USD (Gold)（E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（本片演示 XAU/USD，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| kA-9j1Dd6r8:I01 | Gold / XAUUSD（连续演示2个多头实例与1个空头实例，见 E001—E005） | 黄金（XAU/USD）及所有主要与交叉外汇品种（分形原理适用于从周线、日线到15分钟图的所有周期，但在周/日高周期胜率最高，见 E003） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| klxX91-zBvM:I01 | XAU/USD（Gold 黄金，见 E001—E006） | 黄金（XAU/USD）及主要外汇品种（E001—E006） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| kuHkTK7hqS8:I01 | EUR/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, JPY:097741 | unsupported_price_symbol |
| kw72HM406As:I01 | USD/CAD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, GOLD:088691 | unsupported_price_symbol |
| m3k2qMdPkp4:I01 | AUD/CAD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 AUD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, CAD:090741 | unsupported_price_symbol |
| mGlM1dHxDns:I01 | EUR/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741 | configured_price_symbol |
| nQjPX0-mM0Y:I01 | USD/CAD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741 | unsupported_price_symbol |
| nWaST6z2h3w:I01 | EUR/AUD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/AUD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, EUR:099741 | unsupported_price_symbol |
| ndcFi9OLcbU:I01 | NZD/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 NZD/USD，见 E001—E005） | explicit_broad_scope | EURUSD | NZD:112741 | unsupported_price_symbol |
| nucSVEeB4AA:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| oB2q4mSp26I:I01 | CAD/CHF（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 CAD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741, CHF:092741 | unsupported_price_symbol |
| oh2Co4rymPE:I01 | EUR/USD（E001—E006） | 主要外汇货币对（本片演示 EUR/USD，见 E001—E006） | explicit_broad_scope | EURUSD | GOLD:088691 | configured_price_symbol |
| oh2Co4rymPE:I02 | EUR/USD（E004、E006） | 同I01（EUR/USD等，见 E004、E006） | inherits_I01_scope | EURUSD | GOLD:088691 | configured_price_symbol |
| os0luw3kOJU:I01 | GBP/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742, JPY:097741 | unsupported_price_symbol |
| p8hSY5oIIPE:I01 | AUD/CHF（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 AUD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, CHF:092741 | unsupported_price_symbol |
| pz6dmApFiAc:I01 | EUR/NZD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/NZD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, NZD:112741 | unsupported_price_symbol |
| qJfUS5zvtzY:I01 | EUR/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741 | configured_price_symbol |
| r0-lcrT_Exw:I01 | EUR/USD（E001—E005） | 拥有CFTC COT数据与散户情绪数据的主要外汇品种（本片演示 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741 | configured_price_symbol |
| r8geOlqHzN4:I01 | EUR/AUD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/AUD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, EUR:099741 | unsupported_price_symbol |
| rPxGwPZAMn0:I01 | EUR/GBP（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/GBP，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, GBP:096742 | unsupported_price_symbol |
| rkJ91498RfM:I01 | USD/CHF（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741, GOLD:088691 | unsupported_price_symbol |
| rkJ91498RfM:I02 | USD/CHF（作者前一次已验证成功的分析，见 E001、E002） | 同I01（USD/CHF等，见 E001、E002） | inherits_I01_scope | EURUSD | CHF:092741, GOLD:088691 | unsupported_price_symbol |
| rm4onboZgVE:I01 | USD/CAD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741 | unsupported_price_symbol |
| roEPMK1kbzU:I01 | Silver (XAG/USD)（E001—E005） | 白银（XAG/USD）、黄金（XAU/USD）及拥有CFTC COT与散户情绪数据的主要外汇品种（本片演示 Silver / XAGUSD，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | EUR:099741, GOLD:088691 | unsupported_price_symbol |
| s2vV0CZE7oc:I01 | EUR/AUD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/AUD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, EUR:099741 | unsupported_price_symbol |
| s8mjN2QKu9s:I01 | AUD/CHF（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 AUD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741, CHF:092741 | unsupported_price_symbol |
| sQlk0wTiuW4:I01 | XAU/USD（Gold 黄金，见 E001—E005） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（本片全程以 Gold 黄金实盘图表拆解，见 E001—E005） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| sQlk0wTiuW4:I02 | XAU/USD（Gold 黄金1小时图连续4次回调突破前高演示，见 E004） | 同I01（黄金 XAU/USD 及主要外汇品种，见 E004） | inherits_I01_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| tJt_Lb-N-sA:I01 | Gold / XAUUSD（E001、E002） | 黄金（XAU/USD）及主要外汇货币对（本片演示 Gold，见 E001、E002） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| tJt_Lb-N-sA:I02 | GBP/USD（E003—E005） | 拥有CFTC COT数据的主要外汇品种（本片演示 GBP/USD，见 E003—E005） | explicit_broad_scope | EURUSD | GBP:096742 | unsupported_price_symbol |
| tUZWV82LQ_s:I01 | EUR/USD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示全市场交易量最大的 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741 | configured_price_symbol |
| ujwEQ_yNJYY:I01 | USD/CAD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741 | unsupported_price_symbol |
| vPBoCCMP3b4:I01 | GBP/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 GBP/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | GBP:096742, JPY:097741, NZD:112741 | unsupported_price_symbol |
| vUKximNKyO8:I01 | AUD/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 AUD/USD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741 | unsupported_price_symbol |
| w098MFtI0pk:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| w3XdnIklhM4:I01 | NZD/JPY（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 NZD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | GOLD:088691, JPY:097741, NZD:112741 | unsupported_price_symbol |
| xSTDRrkuP1Y:I01 | EUR/USD（E001—E005） | 主要外汇货币对（本片演示 EUR/USD，见 E001—E005） | explicit_broad_scope | EURUSD | 無可映射 hint | configured_price_symbol |
| xrrx1D81TJo:I01 | USD/JPY（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/JPY，见 E001—E005） | explicit_broad_scope | EURUSD | JPY:097741 | unsupported_price_symbol |
| xytBZD5NhQI:I01 | USD/CAD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CAD，见 E001—E005） | explicit_broad_scope | EURUSD | CAD:090741 | unsupported_price_symbol |
| y1C7hIJ_8JQ:I01 | EUR/NZD（E001—E005） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/NZD，见 E001—E005） | explicit_broad_scope | EURUSD | EUR:099741, NZD:112741 | unsupported_price_symbol |
| yTXDg5c1R6A:I01 | NZD/CAD（E001—E005） | 外汇主要与交叉货币对（只要其组成货币在CFTC有对应的期货COT报告，如AUD、NZD、CAD、EUR、GBP、JPY、CHF、USD，本片演示 NZD/CAD，见 E001、E004） | explicit_broad_scope | EURUSD | CAD:090741, CHF:092741, EUR:099741, GBP:096742, JPY:097741, NZD:112741 | unsupported_price_symbol |
| yqavZ51T3WQ:I01 | USD/CHF（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 USD/CHF，见 E001—E005） | explicit_broad_scope | EURUSD | CHF:092741 | unsupported_price_symbol |
| z6JhopCTST4:I01 | Gold / XAUUSD（E001） | 黄金（XAU/USD）及拥有CFTC COT数据的主要外汇品种（本片演示 Gold，见 E001） | explicit_broad_scope | EURUSD, XAUUSD | GOLD:088691 | configured_price_symbol |
| z6JhopCTST4:I02 | EUR/CHF（E002、E003） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 EUR/CHF，见 E002、E003） | explicit_broad_scope | EURUSD | CHF:092741, EUR:099741 | unsupported_price_symbol |
| z6JhopCTST4:I03 | NZD/JPY（E004） | 拥有CFTC COT数据的主要与交叉货币对（本片演示 NZD/JPY，见 E004） | explicit_broad_scope | EURUSD | JPY:097741, NZD:112741 | unsupported_price_symbol |
| z6JhopCTST4:I04 | GBP/USD（E005） | 拥有CFTC COT数据的主要外汇品种（本片演示 GBP/USD，见 E005） | explicit_broad_scope | EURUSD | GBP:096742 | unsupported_price_symbol |
| zUZlXIw4KiQ:I01 | AUD/USD（E001—E005） | 拥有CFTC COT数据的主要外汇货币对（本片演示 AUD/USD，见 E001—E005） | explicit_broad_scope | EURUSD | AUD:232741 | unsupported_price_symbol |

JSON 保留逐鍵 fingerprint、範圍、hint mapping、輸入 SHA 與邊界。
