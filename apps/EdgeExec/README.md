# 自治執行器面板兼看門狗（FxExec.exe）

工作站上的小程式：顯示執行器的運行狀態，並負責讓 Python 執行器一直在跑（看門狗）。面板本身不下任何交易指令。

## Windows 工作站

家裡和辦公室都從 `C:\FXWorkstation` 雙擊「外匯工作站」。舊的「FX Edge Executor」和「FX Workstation Client」捷徑也會喚回同一個視窗。按右上角關閉會縮到系統匣，行情接收繼續運行。

- **工作站總覽** 顯示各品種行情與缺口、主系統回傳和研究接收狀態。休市時仍會提示已知缺口和執行器告警。版本、時間、筆數、磁碟和看守紀錄放在「進階診斷」。
- **研究任務** 可以檢視任務、暫停或恢復接收新研究任務、展開本機設定。暫停研究不會中斷已指派的工作，也不會停止收行情。系統匣的「暫停執行器」是另一項獨立操作。
- 初次換版若舊視窗仍在，先儲存尚未送出的研究設定，關閉舊研究視窗。再從系統匣選「結束面板」，詢問是否同時停止執行器時選「否」，然後開啟任一捷徑。已在運行的行情接收器會由新面板接手監看。

### 行情管理

主控在歷史數據或實時頁增減自動採集品種後，工作站接收同一份清單。總覽依本機實際回報顯示狀態。清單已送達但尚未收到該品種時會顯示「待同步」，沒有新鮮心跳時會顯示「待確認」。舊版以券商伺服器命名的行情來源留在診斷紀錄。不同設備可以共用同一伺服器，同機多個終端各自檢查。交易帳本和送單授權仍分開核對帳戶與伺服器。

行情更新使用 `.edge\ea\quotes` 內的 `FxBridgeEA.mq4` 和 `FxBridgeEA.ex4`。安裝器核對原檔、目標版本和唯一的 FXCM 終端，更新前建立備份。遇到未知版本會保留現有檔案。安裝後請按 [MT4 工作站說明](../../mt4/安裝說明.md) 重新載入行情 EA，確認心跳和清單後再驗收。

### 編譯與驗收

所有工作站使用同一份桌面程式。從專案根目錄在 Windows PowerShell 編譯一次，驗收後將同一組 `FxExec.exe` 和 `FxWorker.exe` 放在各工作站根目錄。保留各機的 `config\edge.local.yaml`、交易權限、行情路由及研究資源設定。未安裝整合面板的純研究站仍可單獨運行 `FxWorker.exe`。

```powershell
.\apps\EdgeExec\build.ps1 -OutputPath .\FxExec.exe -ResearchSource .\apps\WindowsWorker\FxWorker.cs
.\apps\WindowsWorker\build.ps1 -OutputPath .\FxWorker.exe
```

整合測試入口為 `tests/windows/FxPanelSmoke.cs`。用 .NET Framework 的 C# 5 編譯器把兩份程式碼與測試入口一起編譯，使用 `/define:WITH_RESEARCH /main:FxExec.PanelSmoke` 並引用兩份建置腳本使用的組件。依次傳入工作站根目錄和獨立的測試輸出目錄。預設只載入測試資料，`--live-read` 加驗實際狀態和背景輪詢。測試本身不啟動執行器或提交研究設定。

在獨立的 Windows 工作階段，可將兩個待驗的執行檔放進測試輸出目錄，再傳入 `--check-shortcuts` 核對兩個入口都會喚回同一個視窗。此項測試會拒絕使用已有執行環境或本機設定的目錄。

### 全站核對

`deploy_edge.py push` 依同一份清單部署面板來源，一律將研究任務編入面板。它也會寫入工作站設定與令牌，即使指定 `--skip-backend` 仍然如此。只更新介面時，保留各站後端、設定與帳本，僅同步已驗收的兩個執行檔及 `PANEL_SOURCES` 中的來源檔。安裝整合版後，沿用 `deploy_windows_client.py launcher` 即可建立中文捷徑，保留原有 `Start.cmd`。

在主機執行以下唯讀檢查。

```sh
.venv/bin/python scripts/deploy_windows_client.py check-ui windows-mt4 windows-office
```

`same_installation` 代表各站磁碟上的兩個執行檔逐一相符、共用來源與本地一致、整合版和捷徑都已就位。分別重編可能產生不同的執行檔雜湊。任一站離線、檔案缺失或比對不符時指令回傳非零。`desktop` 另列登入桌面的程序名稱。更換磁碟檔案後，舊程式仍可能留在記憶體中，請以「工作站總覽」「研究任務」兩個頁籤確認切換成功。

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
