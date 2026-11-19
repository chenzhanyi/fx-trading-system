# COT 補充批次註冊與運行

本流程只在 `data/cot/eligibility.json` 有逐鍵簽核且完整來源、發布、資料與測試 attestations 通過後，才建立 COT main 的補充 manifest。當前 187 個 key 都是 `blocked_unverified`，因此目前沒有 manifest、沒有候選工作，也沒有正式生成或送篩。

## 後續簽核完成後

1. 在隔離測試中先核實 provider、精確發布時間、來源類別/series、2014 暖機、as-of 截點和 source/freeze/worker 綁定；按 key 寫入 code-pinned eligibility manifest。來源數值符合只代表來源語義，不代表 eligibility 通過。
2. 於正式 checkout 運行 `python scripts/prepare_cot_main_manifest.py`。工具唯讀取簽核、凍結的 187-key source review、權威收件索引/store 和 `/api/inbox`，只選 verified、fingerprint 相符、main、sampling-eligible、尚未導入/預約的 key。以固定 seed `20261120-cot-main-v1` 排序，30 份一批、parallel=1，寫出帶自校驗 SHA 的新 `docs/cot-main-batch-NNN-<sha12>.json`。既有 196-key manifest 和 checkpoint 不變。若沒有合格 key，工具不產生文件。
3. 審閱並提交新 manifest 作為事前登記。只由單一排程器運行：`python scripts/run_registered_cot_batches.py --follow`。它只讀取 tracked manifest，依序啟動每個獨立 COT namespace，並在主 196-key checkpoint 完成及共享 dispatcher lock 空閒後才派發。主批仍優先；不可同時啟動第二個 coordinator。
4. 各 COT manifest 使用 `.cache/cot-main-NNN-<sha12>-coordinator/` checkpoint 和 `reports/cot-main-NNN-<sha12>-reports/`，不覆用主批 checkpoint/report。正常主批結束後，第二輪追蹤器可指定補批路徑：

   ```sh
   python scripts/track_main_batch_second_round.py --follow \
     --reports-dir reports/cot-main-NNN-<sha12>-reports \
     --state-dir /Users/mac/Projects/外匯交易系統/.cache/cot-main-NNN-<sha12>-coordinator
   ```

5. 真實開發工作需要額度或資源時，建立該 COT namespace 狀態目錄的 `PAUSE`，或用相同 manifest 執行 `python scripts/main_batch_coordinator.py --namespace cot-main-NNN-<elig-sha12> --manifest-path docs/cot-main-batch-NNN-<manifest-sha12>.json --pause`。工作結束後以相同兩個身份參數加 `--resume`，或移除該補批的 `PAUSE`；程式仍須重新確認額度、開發佔用、模型政策與 plan ownership，未知額度不會恢復派工。不要直接恢復 native quota-paused 或別人的 plan。

Manifest 只會在成為 tracked 文件後被排程器採用；註冊順序和完整性由 sequence、內容 SHA、來源索引 SHA、逐鍵 fingerprint、symbol、family mapping 共同鎖定。後續新批只能附加，不改寫歷史 manifest 或重排已登記工作。
