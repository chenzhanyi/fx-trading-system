# Real03 缺口影子暫停範圍驗收（2026-11-20）

## 固定缺口與全域政策

`config/real03_gap_spread.yaml` 固定 XAUUSD、EURUSD 共用的回補缺口為 `[2026-11-17 06:45, 2026-11-18 05:14) UTC`。缺口期間的 Real03 回補 ask 需要用事前凍結的、逐品種完整時段點差 profile；profile 必須同時滿足兩品種全部時段桶。未達標時，缺口內回補報價可能沒有可用 ask，不能讓需要這段行情的策略越過缺口執行。

`GapReplayRelease` 的一次性舊帳延續範圍仍固定為四本：`fxcm-eur-cz1`、`fxcm-eur-ma`、`fxcm-xau-ma`、`auto-yt-b60b-zn-3ne-639d-i01-v1-xauusd`。四本即使游標或狀態顯示已越過缺口，也必須等 profile 完成、固定四本重放及 compare 完成後才恢復。Pipeline 啟動會從持久化 market snapshot 重建 execution；新建 pipeline 初次啟動會讀 `start - warmup_days` 至目前的行情。因此不能單看已保存的 `as_of` 判定其暖機不受缺口影響。

## 只讀正式狀態

對正式 `data/shadow/` 的唯讀盤點顯示現存四本正好是以上四個 target，品種為兩個受保護品種，全部停在 `2026-11-17 06:45 UTC`，狀態為 `gap`。沒有發現 target 清單以外的現存 pipeline。

`config/settings.yaml` 的自動加入來源只允許 EURUSD、XAUUSD；目前預設 `warmup_days` 為 30。因此 11 月 20 日新自動加入的策略，啟動時 30 天暖機區間仍包含 11 月 17–18 日缺口，profile 未 ready 時必須暫停。這是範圍內的資料依賴，不代表可在當下直接新增管道；新管道仍走既有凍結、登記與派工流程。

## 本次範圍修正

Runner 不再單按 symbol 封鎖所有 EURUSD/XAUUSD journal：

- profile 未 ready 時，固定四本一律暫停；其他 pipeline 只在 `start - warmup_days` 至本輪讀取時間與固定缺口相交時暫停。若起點、暖機長度或設定無法確認，對受保護品種 fail closed。
- profile ready 但四本 continuation/replay/compare 未完成時，仍只按固定 target pipeline ID 暫停四本；新 pipeline 可使用已凍結 profile 讀取補完整個缺口的行情。
- `mode: paused` 的 feed route 繼續無條件阻止其 pipeline。

隔離測試覆蓋四本 target 在不相交的啟動設定下仍被 identity gate 擋住、新建 post-gap 且零暖機的 pipeline 不被未就緒 profile 誤擋，以及 30 天暖機跨越缺口時仍暫停。測試沒有打開正式工作、建立正式管道或修改正式 ledger。
