# 自治執行器狀態面板（FxExec.exe）

工作站上的小面板，只顯示執行器的運行狀態，不會下任何交易指令。

- 編譯：在 Windows 上執行 `powershell -ExecutionPolicy Bypass -File build.ps1 -OutputPath FxExec.exe`（用系統自帶的 .NET Framework 編譯器，不需安裝其他東西）。
- 開啟：雙擊 `FxExec.exe`；預設讀取本機 `http://127.0.0.1:8795`，可用 `FxExec.exe --status-url http://127.0.0.1:埠號/…` 換位址。
- 關閉視窗只會縮到系統匣；右鍵系統匣圖示選「結束面板」才會退出，執行器不受影響。
