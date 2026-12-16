# COT 補充批次註冊與運行

補充清單只收錄正式收件庫已逐鍵核對來源指紋、COT 合約、可用時間及執行證據的 main。四次資格登記依序有 3、27、6、8 份。四批均尚未生成時，以同一種子將 44 個不同收件鍵一起排序，建立 30 與 14 份兩個執行批次，接在原 196 份之後。各鍵可在執行清單查回原登記文件、指紋、品種與家族。[44 份執行清單](cot-main-batch-005-54bae582f0b8.json)

## 資格核對與登記

1. 在隔離測試中先核實 provider、精確發布時間、來源類別/series、2014 暖機、as-of 截點和 source/freeze/worker 綁定；按 key 寫入 code-pinned eligibility manifest。來源數值符合只代表來源語義，不代表 eligibility 通過。
2. 於正式 checkout 運行 `python scripts/prepare_cot_main_manifest.py`。工具唯讀取簽核、凍結的 187-key source review、權威收件索引/store 和 `/api/inbox`，只選 verified、fingerprint 相符、main、sampling-eligible、尚未導入/預約的 key。以固定 seed `20261120-cot-main-v1` 排序，30 份一批、parallel=1，寫出帶自校驗 SHA 的新 `docs/cot-main-batch-NNN-<sha12>.json`。既有 196-key manifest 和 checkpoint 不變。若沒有合格 key，工具不產生文件。
3. 審閱並提交新 manifest 作為事前登記。只由單一排程器運行：`python scripts/run_registered_cot_batches.py --follow`。它核對已提交的清單，只啟動仍負責派工的 COT namespace，並在主 196-key checkpoint 完成及共享 dispatcher lock 空閒後才派發。主批仍優先；不可同時啟動第二個 coordinator。
4. 各 COT manifest 使用 `.cache/cot-main-NNN-<sha12>-coordinator/` checkpoint 和 `reports/cot-main-NNN-<sha12>-reports/`，不覆用主批 checkpoint/report。排程器會按 namespace 啟動第二輪追蹤器，並以同一份正式 manifest 辨識該批。追蹤器會留存新影子管道的行情來源、計算位置和進度。

   > **12-16 起改為第二輪在影子之前。** COT 批次中的候選也先做保留段驗證。同版通過並實際加入影子後，才有管道的行情來源與進度可記。

5. 真實開發工作需要額度或資源時，建立該 COT namespace 狀態目錄的 `PAUSE`，或用相同 manifest 執行 `python scripts/main_batch_coordinator.py --namespace cot-main-NNN-<elig-sha12> --manifest-path docs/cot-main-batch-NNN-<manifest-sha12>.json --pause`。工作結束後以相同兩個身份參數加 `--resume`，或移除該補批的 `PAUSE`；程式仍須重新確認額度、開發佔用、模型政策與 plan ownership，未知額度不會恢復派工。不要直接恢復 native quota-paused 或別人的 plan。

Manifest 只會在成為 tracked 文件後被排程器採用；註冊順序和完整性由 sequence、內容 SHA、來源索引 SHA、逐鍵 fingerprint、symbol、family mapping 共同鎖定。後續登記按序附加。序號 005 承接 001–004 的全部收件鍵；排程器只派 005。首次派工前再次比對舊登記的進度檔、報告、收件庫與原生計劃收據。兩個執行批次共用的順序 SHA-256 為 `82e3af27214ee42b8c16675fce899e6366dfc235ed93ce43c6ccc44a4c03eb50`。
