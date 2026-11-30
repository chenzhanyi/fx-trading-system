# FxOrderEA（下單 EA）安裝與部署說明

FxOrderEA 是**下單**版 EA（橋接協議 v2，`docs/橋接協議.md` 文末）。它只在指定的**模擬**帳戶上執行 Mac 下單網關發來的指令，與只讀行情 EA（FxBridgeEA）分開掛在不同圖表。

**現行方式（`live_gateway.order_mt4.mode: attached`，倉庫預設）**：下單 EA 掛在 Demo 工作站 Administer 桌面上**原有的 MT4**（另開一張 EURUSD 圖，套模板 `FxOrder`），見下面「〇、掛在原有 MT4」。選單列沒有 `mt4-order-demo` 這一項；下單 EA 是否在線顯示在 `order-gateway` 那一行。

**備案（`mode: headless`）**：mt4ssh 帳戶下的無介面可攜 MT4，由服務 `mt4-order-demo` 管理（第一至第七節）。11-30 實測：session 0 下只做完 Migration／LiveUpdate，不登入、不載入 EA、數十秒內自行退出，所以目前不用；代碼與部署腳本保留。

P3 只許 Demo：網關（`config/live_routing.yaml`）與 EA（輸入參數）都只認 `FXCM-USDDemo02` 帳號 `52147990` 且 `IsDemo()`；網關總開關 `live_gateway.send_enabled` 預設 `false`（只算不送）。

## 〇、掛在原有 MT4（現行方式；在那台電腦的桌面上操作）

`FxOrderEA.ex4` 已放在那個 MT4 的 `MQL4\Experts`，模板 `templates\FxOrder.tpl` 已含 EA 與全部參數。只要四步：

1. **檔案 → 新圖表 → EURUSD**（另開一張，不要動只讀 EA 那張圖）。
2. 在新圖表上**按右鍵 → 模板 → FxOrder**。
3. 按亮工具列的 **「自動交易」** 按鈕（變綠色）。
4. 看圖表右上角 EA 名稱旁的臉：**笑臉**就好了。若是**灰色臉**，或日誌說不允許交易：在圖表上按 **F7**，「常用」頁勾選 **「允許實時交易」**，按確定。

**確認成功**（任一處即可）：

- MT4 下方「終端」窗口的 **專家** 頁出現：`FxOrderEA 2.00 已啟動：2 個品種 → http://127.0.0.1；守衛 通過`。若寫「守衛 未通過」，是帳號或伺服器不是 52147990／FXCM-USDDemo02，或不是模擬帳戶。若出現錯誤 4060，見第四節第 5 點（WebRequest 白名單要有 `http://127.0.0.1`，只讀 EA 已用同一個地址，通常已在）。
- Mac 選單列：`order-gateway` 那一行顯示 **「下單 EA：在線（#52147990 FXCM-USDDemo02）」**；離線會顯示「下單 EA：離線 N 秒」；帶「未允許自動交易」就是第 3、4 步沒做完。
- Mac 終端：`.venv/bin/python -m fx live gateway status` 顯示「EA：FXCM-USDDemo02 #52147990 demo，快照 N 秒前」。

**停用**：把這張圖的 EA 移除（圖表右鍵 → 智能交易系統 → 刪除）或直接關掉這張圖；只讀 EA 那張圖不受影響。網關總開關（`send_enabled`）關著時，即使 EA 在線也不會收到任何指令。

> 兩個 EA 在同一個終端、同一個帳號：沒有「兩個終端同時登入」的問題（第六節只適用於 headless 備案）。兩個 EA 互不干擾：只讀 EA 不下單；下單 EA 只動 magic 屬於登記策略的票據。

## 一、拓撲（headless 備案）

```
Mac：order-gateway（127.0.0.1:8791）◀── relay-demo（SSH）──▶ Windows 127.0.0.1:80（http80_relay.py）
                                                                 ▲
Windows（mt4ssh 帳戶，session 0）：%USERPROFILE%\fx-order-mt4\terminal.exe /portable  ← FxOrderEA（WebRequest http://127.0.0.1）
Windows（Administer 桌面，session 1）：原有 MT4 + FxBridgeEA（只讀行情，不動）
```

- 遠端呼叫**一律不用 stdin**（11-30 實測：mt4ssh 的 SSH 會話裡 PowerShell 讀 stdin 會卡死，`$input` 要等 EOF）。腳本與資料檔先用 scp 上傳到 `.fx-shadow-worker/order-mt4/tmp/`（相對家目錄），再執行 `powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File <路徑> -參數 值`，命令列只有幾十字。含令牌或密碼的資料檔：Mac 端暫存在 0700 臨時目錄、上傳後即刪；遠端腳本讀完第一件事就刪；tmp 與 state 目錄由 `lockdir.ps1` 收緊為只有 mt4ssh。Windows OpenSSH 的 scp 按本機 0600 給上傳檔設「空 DACL」（誰都讀不了，11-30 實測），所以每次上傳後緊接著 `icacls <該檔> /reset /Q`，讓它改回繼承 tmp 目錄的權限；只重設單一檔案，不對 tmp 目錄用 `/reset /T`（那會把 tmp 自身的收緊權限也還原）。
- Mac 端兩個受管服務（選單列 App）：`order-gateway`（下單網關）、`mt4-order-demo`（經 SSH 拉起並保持遠端無介面 MT4；停服務 = 遠端 terminal.exe 結束）。
- 下單 EA 的請求走與只讀 EA 同一個 Windows 本機轉接（`http80_relay.py`）；v2 三個路徑由 Mac 端 `sshrelay.py` 轉給網關。**`http80_relay.py` 需先更新到含 v2 路徑的版本**（見第三節第 1 步）。

## 二、部署前檢查（Mac）

1. `.venv/bin/python -m pytest -q tests/test_live_gateway.py tests/test_live_protocol_v2.py tests/test_live_order_mt4.py` 全綠。
2. `.venv/bin/python scripts/deploy_order_mt4.py --plan`：本機印出計劃（目標主機、可攜目錄、啟動設定），不連線。
3. 選單列 App 重新安裝／重啟（新版才認得 `order-gateway`、`mt4-order-demo` 兩個服務；ServiceHost 白名單是精確比對）。

## 三、部署步驟

| # | 做什麼 | 經 SSH 可做 | 需要 MT4 介面 |
|---|---|---|---|
| 1 | 把新版 `mt4/http80_relay.py` 放到工作站的轉接目錄，然後在選單列**重啟 relay-demo**。`Host.upload_command(local, remote)` 的遠端路徑是**相對於 mt4ssh 家目錄**，不是 `.fx-shadow-worker`：必須寫成 `host.upload_command("mt4/http80_relay.py", ".fx-shadow-worker/http80_relay.py")`（寫成 `"http80_relay.py"` 會落在家目錄根，轉接仍跑舊版）。上傳後可用 `Select-String -Path $env:USERPROFILE\.fx-shadow-worker\http80_relay.py -Pattern bridge/v2` 確認 | ✔（scp；重啟 relay-demo 會讓 Demo 行情中斷幾秒） | — |
| 2 | `scripts/deploy_order_mt4.py --dry-run`：遠端檢查安裝目錄、metaeditor、可攜副本狀態，不寫任何東西 | ✔ | — |
| 3 | `scripts/deploy_order_mt4.py`：建可攜副本（頂層檔案 + config、MQL4、Sounds、templates）、原樣複製 `accounts.dat`、寫 EA 源碼／參數預設（含令牌）／啟動設定、用副本的 `metaeditor.exe /portable /compile` 編譯（0 errors 且 .ex4 更新才算成功，日誌回傳） | ✔ | — |
| 4 | 選單列啟動 `order-gateway`（總開關仍關）→ 啟動 `mt4-order-demo` | ✔ | — |
| 5 | 驗證（見第四節）：登入、EA 掛上、WebRequest、只讀 EA 沒斷 | ✔（看會話輸出的 FXLOG 行、網關狀態） | 只在備案時 |
| 6 | 探測：停 `order-gateway`，在 Mac 開總開關（`send_enabled: true`），跑 `.venv/bin/python -m fx live gateway probe`；看結果檔 `config/broker_rules/FXCM-USDDemo02.json` 的 `mode` | ✔ | — |
| 7 | `mode=hedging` ⟹ 啟動 `order-gateway`，用 `fx live drill emit --step 0..8` 逐步演練，每步看 `fx live gateway status` 與 MT4 票據 | ✔ | — |
| 8 | 演練完關總開關（`send_enabled: false`），重啟 `order-gateway` | ✔ | — |

**憑據**（用戶 2026-11-30 決定）：部署腳本把 Administer 資料目錄 `...\Terminal\BB190E062770E27C3E79391AB0D1A117\config\accounts.dat` **原樣複製**到副本的 `config\`：只讀來源、絕不寫回、不讀內容、不解析、不印、不上傳到 Mac，日誌只記「copied」和 sha256 前 8 位。啟動設定只寫 `Login=52147990`、`Server=FXCM-USDDemo02`，不寫密碼。已複製過就跳過（`--refresh-accounts` 重抄；`--no-copy-accounts` 不抄）。

**備案**（只在登入失敗時）：`.venv/bin/python scripts/setup_order_mt4_credentials.py`，由用戶自己在終端機執行：getpass 讀密碼，寫進只給本人權限的暫存資料檔，上傳到只給 mt4ssh 的遠端 tmp 目錄後，Mac 端立即刪除；遠端腳本讀完即刪，再把 `Password=` 行寫進副本啟動設定並收緊權限。密碼不進命令列、不印、不記日誌。登入成功一次後可 `--remove` 刪掉密碼行再重啟確認。

## 四、驗證點（依序）

1. **session 0 能否穩定運行**（第一個驗證點）：協調者 11-30 實測過可攜副本在 session 0 啟動、存活 25 秒以上、Migration 與 LiveUpdate 正常。正式部署再確認：`mt4-order-demo` 的日誌（`.cache/service-manager/logs/mt4-order-demo.out.log`）出現 `FXSESSION started <pid> session=0`，且 10 分鐘後仍在、沒有 `terminal exited`。
   - 失敗備案：① 用 `schtasks` 建一個 mt4ssh 的「只在使用者登入時執行」排程（需要 mt4ssh 互動登入一次）；② 改由 Administer 桌面 session 1 的排程啟動可攜副本（需 Administer 協助建排程；仍由 Mac 經 SSH 觸發與結束排程）；③ 退回在原有 MT4 另開一張圖掛 FxOrderEA（不再隔離，最後選項）。
2. **登入**：會話輸出出現 `FXLOG ... authorized on FXCM-USDDemo02`（或同義）；出現 `login ... failed` ⟹ 複製來的 accounts.dat 不能用（可能綁定原 Windows 帳戶或安裝）⟹ 用第三節的 getpass 備案。
3. **兩個終端同時登入同一帳號**：見第六節。部署後先觀察 relay-demo 的心跳。
4. **EA 掛上且允許交易**：FXLOG 出現 `FxOrderEA 2.00 已啟動 … 守衛 通過`；網關狀態 `ea.terminal.trade_allowed=true`、`guard_ok=true`。
5. **WebRequest 白名單**：MT4 啟動設定是否接受 `[Experts] WebRequest=1 / WebRequestUrl=…` **未經證實**（MT5 有此鍵）。驗證：網關狀態檔出現 EA 快照（`fx live gateway status` 顯示「EA：FXCM-USDDemo02 #52147990 demo」）。若 FXLOG 出現錯誤 4060：
   - 備案 A：從 Administer 資料目錄只讀複製白名單所在的設定檔（MT4 build 1400 系通常在 `config\common.ini` 的 `[Experts]` 段；先用 `Select-String -Pattern WebRequest` 只讀確認在哪個檔，再把那一段合併進副本的同名檔）；
   - 備案 B：以 mt4ssh 互動登入一次（RDP），在副本 MT4 的「工具 → 選項 → EA 交易」勾選並加入 `http://127.0.0.1`，之後設定會留在副本裡。
6. **AutoTrading**：啟動設定 `AllowLiveTrading=1`、`Enabled=1` 應自動打開；網關狀態 `trade_allowed=false` 時同樣用備案 B 在介面上打開一次。

## 五、EA 輸入參數（部署腳本寫進 `MQL4\Presets\FxOrderEA.set`）

| 參數 | 值 |
|---|---|
| `InpUrl` | `http://127.0.0.1`（Windows 本機轉接） |
| `InpToken` | 共享令牌（與行情接收端相同；由部署腳本經上傳的資料檔寫入，資料檔用完即刪，不顯示） |
| `InpLogin` / `InpServer` | `52147990` / `FXCM-USDDemo02`（EA 守衛：不符或非模擬帳戶一律不取指令） |
| `InpSymbols` | `EURUSD,XAUUSD` |
| `InpSlippage` | 3（point） |
| `InpMaxRetries` | 3（只對 138、4、135、136、146 重試） |
| `InpBookSec` | 5 |

手動安裝（備案 B 或不用無介面時）：把 `FxOrderEA.mq4` 放進 `MQL4\Experts`，MetaEditor F7 編譯（`0 error(s)`），工具 → 選項 → EA 交易：勾「允許自動交易」「允許 WebRequest」並加入 `http://127.0.0.1`；拖到任一圖表，「常用」頁勾**允許實時交易**，輸入參數照上表，打開工具列的「自動交易」按鈕。命令列編譯：`metaeditor.exe /portable /compile:"<路徑>\FxOrderEA.mq4" /log:"<路徑>\FxOrderEA.compile.log"`（日誌可能是 UTF-16，部署腳本按 BOM 判斷；終端日誌用 `Get-Content -Encoding Default`）。

## 六、兩個終端同時登入同一帳號（Demo02）

下單 EA 與只讀行情 EA 用同一個帳號 52147990。MT4 伺服器通常允許同一帳號在多個終端同時登入（各自一條連線）；若 FXCM 的模擬伺服器限制同帳號連線數，常見現象是**後登入的把先登入的踢下線**：被踢的終端日誌反覆出現 `connection to … lost` / 重新 `authorized`，或停在「無連接」。最壞情況是兩邊輪流互踢。

部署時先檢查：
1. 啟動 `mt4-order-demo` **之前**記下 relay-demo 的狀態與 `bridge status` 裡來源 `fxcm-usddemo02` 的「最後一根」與心跳時間。
2. 啟動後 5–10 分鐘內：`.venv/bin/python -m fx bridge status` 的 Demo02 心跳持續更新（≤ 30 秒）、最後一根在走、沒有新缺口；只讀 EA 所在 MT4 的日誌沒有反覆斷線重連（可經 SSH 唯讀看 Administer 資料目錄 `logs\<日期>.log`，`Get-Content -Encoding Default`）。
3. 同時網關狀態的 `ea.terminal.connected=true` 且快照持續更新。
4. 任一邊反覆斷線 ⟹ 立即在選單列停 `mt4-order-demo`（遠端 terminal.exe 隨之結束），恢復只讀 EA；之後改用另開的 Demo 帳號給下單 EA（`config/live_routing.yaml` 與 `live_gateway.order_mt4` 的 login 一起改）。

## 七、斷線與重連

斷開 SSH **不會**結束遠端 PowerShell 及其子程序（11-30 實測），所以會話改用「租約檔 + 看門狗」：

- **啟動**：`start.ps1` 先清掉同路徑的舊 terminal 與舊看門狗（按 pid 檔與副本路徑），寫租約檔，再用 Start-Process 拉起 `terminal.exe /portable` 和看門狗 powershell（兩者都脫離 SSH），pid 記在 `.fx-shadow-worker\order-mt4\state\`。
- **保活**：`mt4-order-demo` 每 10 秒經一次短 SSH（共用連線）跑 `keepalive.ps1`：terminal 與看門狗都活著才更新租約時間，並回報兩者的 pid 與存活狀態。
- **看門狗**：每 5 秒檢查一次；租約超過 45 秒沒更新 ⟹ 結束 terminal、刪 pid 與租約檔、自我結束；terminal 自己退出 ⟹ 看門狗也退出；被新看門狗取代 ⟹ 退出。日誌在 `state\watchdog.log`。
- **停止**：Mac 服務收到 SIGTERM ⟹ 主動跑 `stop.ps1`，按 pid 結束看門狗、按副本路徑結束 terminal、刪租約與 pid 檔。停止腳本沒跑成（例如 SSH 斷）⟹ 45 秒後看門狗兜底。
- **遠端掛了**：保活回報 terminal 或看門狗不在 ⟹ Mac 端先跑停止腳本清殘餘，再以非零退出，launchd 依受管服務設定（KeepAlive、10 秒節流）重拉，重拉時 `start.ps1` 先清舊進程。
- **健康**：選單列看兩樣：網關裡下單 EA 的快照（30 秒內）、最近一次保活 SSH 成功（30 秒內；狀態檔 `data/live_gateway/mt4order.json`）。
- 遠端 MT4 不在線期間：網關收不到快照 ⟹ 不規劃、不送；已有倉位的止損止盈在券商端照常生效。重連後 EA 換 boot ⟹ 網關先對賬再繼續。
- 手動檢查殘留：`Get-Process terminal,powershell | Select Id,ProcessName,Path`；正常停止後副本路徑的 terminal 與看門狗都不應存在。

## 八、常見錯誤碼

| 錯誤碼 | 含義 |
|---|---|
| 4060 | WebRequest 白名單沒有 `http://127.0.0.1`（見第四節第 5 點） |
| 4109 / 133 | 不允許交易：自動交易按鈕或「允許實時交易」沒開 |
| 130 | 止損止盈距離小於券商最小距離 |
| 131 | 手數不合步長或上下限 |
| 138 | 重報價（EA 會重試） |
| 145 | 價格在凍結區間內，不可改單 |
| 149 | 券商禁止對沖 |
| 150 | 券商要求先進先出 |
| -1 至 -7 | EA 自身檢查（見協議文件 v2 一節） |
