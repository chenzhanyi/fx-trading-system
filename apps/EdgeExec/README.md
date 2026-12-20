# 自治執行器面板兼看門狗（FxExec.exe）

工作站上的小程式：顯示執行器的運行狀態，並負責讓 Python 執行器一直在跑（看門狗）。面板本身不下任何交易指令。

## 家用工作站

開啟「FX Edge Executor」或「FX Workstation Client」其中一個即可。安裝整合版後，兩個捷徑都會開啟同一個「外匯工作站」視窗。重複開啟會喚回原視窗。按右上角關閉會縮到系統匣，行情接收繼續運行。

- **工作站總覽** 顯示各品種行情與缺口、主系統回傳和研究接收狀態。休市時仍會提示已知缺口和執行器告警。版本、時間、筆數、磁碟和看守紀錄放在「進階診斷」。
- **研究任務** 可以檢視任務、暫停或恢復接收新研究任務、展開本機設定。暫停研究不會中斷已指派的工作，也不會停止收行情。系統匣的「暫停執行器」是另一項獨立操作。
- 初次換版若舊視窗仍在，先儲存尚未送出的研究設定，關閉舊研究視窗。再從系統匣選「結束面板」，詢問是否同時停止執行器時選「否」，然後開啟任一捷徑。已在運行的行情接收器會由新面板接手監看。

### 編譯與驗收

從專案根目錄在 Windows PowerShell 編譯。家用機需將兩個執行檔放在同一工作站根目錄，並沿用該機的 `config\edge.local.yaml`。未安裝整合面板的研究站仍可單獨運行 `FxWorker.exe`。

```powershell
.\apps\EdgeExec\build.ps1 -OutputPath .\FxExec.exe -ResearchSource .\apps\WindowsWorker\FxWorker.cs
.\apps\WindowsWorker\build.ps1 -OutputPath .\FxWorker.exe
```

整合測試入口為 `tests/windows/FxPanelSmoke.cs`。用 .NET Framework 的 C# 5 編譯器把兩份程式碼與測試入口一起編譯，使用 `/define:WITH_RESEARCH /main:FxExec.PanelSmoke` 並引用兩份建置腳本使用的組件。依次傳入工作站根目錄和獨立的測試輸出目錄。預設只載入測試資料，`--live-read` 加驗實際狀態和背景輪詢。測試本身不啟動執行器或提交研究設定。

在獨立的 Windows 工作階段，可將兩個待驗的執行檔放進測試輸出目錄，再傳入 `--check-shortcuts` 核對兩個入口都會喚回同一個視窗。此項測試會拒絕使用已有執行環境或本機設定的目錄。

## 獨立執行器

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
