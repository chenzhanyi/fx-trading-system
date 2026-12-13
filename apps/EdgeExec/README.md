# 自治執行器面板兼看門狗（FxExec.exe）

工作站上的小程式：顯示執行器的運行狀態，並負責讓 Python 執行器一直在跑（看門狗）。面板本身不下任何交易指令。

- 編譯：在 Windows 上執行 `powershell -ExecutionPolicy Bypass -File build.ps1 -OutputPath FxExec.exe`（用系統自帶的 .NET Framework 編譯器，不需安裝其他東西）。
- 放置：`FxExec.exe`、`Install-Edge.ps1`、`Install-Edge.cmd` 放在工作站根目錄（其下有 `runtime\python.exe`、`src\`）。根目錄預設為 exe 所在資料夾，可用 `--root 路徑` 覆寫。
- 開啟：雙擊 `FxExec.exe`；預設讀取本機 `http://127.0.0.1:8795`，可用 `--status-url` 換位址。
- 關閉視窗只會縮到系統匣。

## 安裝（登入自動啟動）

在桌面帳戶（和 MT4 同一個登入會話）雙擊 `Install-Edge.cmd`。它會建立排程任務「FX Edge Executor」（登入時啟動、一般權限；失敗則改放「啟動」資料夾捷徑），另建桌面捷徑，並立即啟動一次。不需要管理員權限，不改防火牆，不動其他排程任務或 MT4。

## 看門狗規則

- 啟動指令：`runtime\python.exe -u -m fx.edge run`，工作目錄為根目錄，環境變數 `FX_EDGE_CONFIG=<根>\config\edge.local.yaml`。輸出追加到 `<根>\.edge\logs\executor-YYYYMMDD.log`，保留 14 天。
- 退出碼：0 正常停止（10 秒後重啟）；3 已有實例在跑（60 秒後再看）；4 暫停中；5 行情埠被佔用（10 秒後重試）；其他非零視為崩潰，退避 2、4、8…最多 60 秒重啟，連續正常運行 10 分鐘後退避歸零。
- 面板啟動時若狀態埠已有回應，只監看，不重複啟動。

## 暫停與恢復

- 暫停檔：`<根>\.edge\run\hold`。存在就不啟動執行器（執行器自己也會檢查並乾淨退出）；每 5 秒檢查一次，檔案消失就啟動。
- 主系統經 SSH 建立或刪除這個檔。面板右鍵選單有「暫停執行器」「恢復執行器」（各需確認），作用等同建立／刪除此檔；面板沒有其他刪除它的入口。
- 右鍵「結束面板」會問「同時停止執行器？」：選「是」會寫入 `<根>\.edge\run\stop-request`，等執行器退出（最多 15 秒，逾時才強制結束）；選「否」只關面板，執行器繼續跑，下次開面板會接手監看。
