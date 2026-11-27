# Office 轉接跨國連線排查

Office SSH 轉接（`relay-office`）從 Mac 經 Tailscale 直連辦公室 Windows 工作站的 SSH。`config/settings.yaml` 的 `shadow.workers.windows-office` 設定預設使用 `fxoffice`、TCP `22`、連線逾時 `30` 秒。`[127.0.0.1]:9090` 是沿用的主機金鑰別名，實際連線走 Tailscale，不依賴 UU 的 `9090` 映射。

## 先判斷是哪一種故障

| 情況 | 症狀 | 日誌或狀態關鍵字 | 退出碼 | 是否會自動恢復 |
| --- | --- | --- | --- | --- |
| 跨國網路／SSH 逾時或閃斷 | `FX` →「依賴狀態」的「Office Tailscale SSH」可能顯示「不可用」，服務仍可能顯示「轉接監控運行中；遠端尚未確認」。 | `relay-office.err.log` 常見 `Operation timed out`、`Connection timed out`、`Timeout, server … not responding`、`Connection reset by peer`。重試間隔內的程序狀態可能是 `restarting`，`error_summary` 可能是 `exit 255`。 | SSH **子程序**通常為 `255`，監控程序繼續運行。 | 會。SSH 結束後，監控約等 10 秒再試。線路恢復且 SSH 認證成功後可重新建立轉接。 |
| 本機設定／受管路徑紀錄核對被拒 | SSH 尚未啟動，服務可能反覆起退。即使「Office Tailscale SSH」顯示「可用」，核對仍可能失敗。 | `SystemManager: Office relay 設定或命令無法核實；請用系統管理工具重新安裝 Office relay`。Runner 再核對時也可能記錄 `service_runner: Office relay 設定無法核實` 或 `relay-office argv 或 bridge wait 設定不符合可信設定`。 | **ServiceHost `78`**。Runner 核對失敗也回傳 `78`。 | 需修正設定並重裝。launchd 會重試非零退出的工作，但相同的設定會再次被拒。 |

選單的 Office 依賴狀態最多探測兩次 TCP，每次最多 3 秒。顯示「可用」只代表 SSH 連接埠有回應，認證及行情仍要看轉接日誌與「實時數據」的 EA 心跳。若狀態檔顯示 `waiting_dependency` 和 `bridge port … was not ready before startup deadline`，先查「MT4 橋接接收端」是否就緒（預設 `127.0.0.1:8790`）。這種等待逾時的退出碼是 `75`。

## 日誌與快速檢查

在專案根目錄操作。`FX` →「開啟日誌資料夾」會開啟 `.cache/service-manager/logs/`。先看 `relay-office.err.log`，再看 `relay-office.out.log`。監控目前狀態在 `.cache/service-manager/services/relay-office.json`，下一次嘗試啟動 SSH 時可能清除上次的 `error_summary`。

```sh
tail -n 80 .cache/service-manager/logs/relay-office.err.log
tail -n 80 .cache/service-manager/logs/relay-office.out.log
launchctl print "gui/$(id -u)/com.fxsystem.6f3e16473b7d.relay_office"
```

看 launchd 輸出中的 `state`、`pid`、`last exit code`（若有）。上面的標籤對應 `/Users/mac/Projects/外匯交易系統`。若專案移到別處，標籤中段會改為解析後專案絕對路徑的 SHA-256 前 12 碼，可在 `~/Library/LaunchAgents/` 核對 `com.fxsystem.*.relay_office.plist`。

### Tailscale 與 TCP

把主機換成 `shadow.workers.windows-office.host` 的實際值。若終端機找不到 `tailscale`，改用 `/Applications/Tailscale.app/Contents/MacOS/Tailscale`。

```sh
OFFICE_HOST='<Office 的 Tailscale 主機>'
OFFICE_PORT=22
tailscale status
tailscale ping "$OFFICE_HOST"
ping -c 5 "$OFFICE_HOST"
nc -vz -G 5 "$OFFICE_HOST" "$OFFICE_PORT"
```

記下 Office peer 是否離線，以及 `tailscale ping` 顯示的直連／中繼（DERP）和延遲。一般 `ping` 無回應時仍可用 `nc` 確認 SSH 連接埠。若 Tailscale 有回應但 TCP 測試持續失敗，請確認辦公室電腦有開機、`sshd` 正在監聽，以及防火牆和 Tailscale 存取規則是否允許 TCP `22`。

### SSH 認證

沿用上面的主機與連接埠。若設定有調整，將帳號、逾時、金鑰別名及兩個檔案路徑換成實際值。出現 `Authenticated to` 後按 `Ctrl-C` 結束。這個測試只建立 SSH 連線，省略 `-R` 以免與既有轉接爭用遠端連接埠。

```sh
/usr/bin/ssh -v -F /dev/null -T -p "$OFFICE_PORT" \
  -o ConnectTimeout=30 -o ConnectionAttempts=1 -o BatchMode=yes \
  -o StrictHostKeyChecking=yes \
  -o "UserKnownHostsFile=$HOME/.ssh/known_hosts_fx_mt4_windows_office" \
  -o GlobalKnownHostsFile=none -o 'HostKeyAlias=[127.0.0.1]:9090' \
  -o IdentitiesOnly=yes -o PasswordAuthentication=no \
  -o KbdInteractiveAuthentication=no -o ForwardAgent=no -o RequestTTY=no \
  -i "$HOME/.ssh/fx_mt4_windows_office" -N "fxoffice@$OFFICE_HOST"
```

`Host key verification failed` 時核對已釘選的主機金鑰與別名。`Permission denied (publickey)` 時核對帳號、身分檔及 Windows 端授權。若認證成功，但服務日誌出現 `remote port forwarding failed`，請查 Windows 端 `127.0.0.1:80` 是否已被佔用，以及 `sshd` 是否允許該反向轉接。

### 受管路徑紀錄

紀錄須為一般檔案、權限 `0600`（`-rw-------`），擁有者 UID 須等於 `id -u`。確認以上條件且檔案不是符號連結後，再用 `json.tool` 檢視。

```sh
record=.cache/service-manager/office-relay-paths.json
id -u
stat -f '%Sp %Lp %Su (uid=%u) %N' "$record"
.venv/bin/python -m json.tool "$record"
```

欄位應有 `format_version`（整數 `1`）、`created_at_utc`（UTC 時間）、`settings_identity`（設定摘要）、`identity_file`、`known_hosts_file`（兩者均為展開後的絕對路徑）及 `paths_checksum`。有路徑變數未設定時，程式才會讀這份紀錄來補齊，並核對設定摘要、校驗值和已成功展開的路徑。

ServiceHost 的設定查詢會隱藏詳細 stderr。可在終端機查看目前環境的解析結果（含本機路徑），或查找 `路徑變數未設定且沒有可信路徑紀錄`、`路徑紀錄格式無效`、`路徑紀錄與目前設定不一致或 checksum 無效` 等錯誤。

```sh
.venv/bin/python -I scripts/service_runner.py --managed --print-office-relay-config
```

## 補齊設定並只重啟 Office 轉接

1. 在管理面板確認沒有依賴 Office 工作站或 Real03 行情的關鍵批次、拉取或寫入。等工作完成後再操作。確認「MT4 橋接接收端」就緒，重啟期間 Real03 行情會短暫中斷。
2. 核對 `config/settings.yaml` 的 `shadow.workers.windows-office` 與 `bridge.bind`／`bridge.port`。預設兩個 SSH 檔案都在 `~/.ssh/`，無須額外環境變數。若 `identity_file` 或 `known_hosts_file` 使用 `$變數名` 或 `${變數名}`，在同一個終端機以 `export 實際變數名='對應絕對路徑或目錄'` 的形式逐一補齊，並確認展開後的兩個檔案可由目前 Mac 使用者讀取。終端機的 `export` 只傳給它啟動的管理指令，launchd 可用生成的紀錄補齊缺少的變數。
3. 確認 `~/Applications/外匯系統管理.app` 已安裝，使用同一個 Mac 帳戶在該終端機執行下列指令。`restart` 會先核實 Office 路徑，再停止並啟動該服務，重寫 `~/Library/LaunchAgents/` 的 Office plist。路徑已完整展開時會一併重寫受管紀錄，若本次靠舊紀錄補齊則沿用舊紀錄。環境已齊備時也可用 `FX` →「Office SSH 轉接」→「重啟」。

   ```sh
   .venv/bin/python scripts/system_manager.py --json restart relay-office
   ```

4. 看輸出的 `ok`、Office 服務和依賴狀態，再核對新的錯誤日誌及 EA 心跳恢復時間。若設定核對在停止前被擋，管理指令會回傳 `1`，並可能顯示 `Office relay 路徑無法核實`。`78` 則從 launchd 狀態與服務日誌確認。

### 紀錄損毀或不再符合設定

補齊所有路徑變數並等到安全時段，先用 `.venv/bin/python scripts/system_manager.py --json stop relay-office` 單獨停止 Office 轉接，確認 `ok` 為 `true`。刪除舊紀錄前先備份。下列做法將原檔移到新建的備份目錄，保留原檔供追查。若原紀錄已不存在，可直接用下一段的 `start`。

```sh
record=.cache/service-manager/office-relay-paths.json
backup_dir=$(mktemp -d .cache/service-manager/office-relay-paths.backup.XXXXXX) && \
  mv "$record" "$backup_dir/"
```

備份成功後，在已補齊變數的同一個終端機啟動 Office 轉接，由系統管理工具重新產生 plist 和紀錄。啟動後重查 `0600`、擁有者、launchd 狀態與 EA 心跳。請避免手改 JSON、校驗值或 plist。

```sh
.venv/bin/python scripts/system_manager.py --json start relay-office
```

## 回報問題時請附上

- 首次發生、重現及最後恢復時間（UTC+8），以及是否換網或設定剛更新。
- `relay-office.err.log` 在問題前後的片段、`launchctl print` 中的狀態及最後退出碼。若看到 `exit 255`，註明出自 SSH 子程序狀態。
- 「Office Tailscale SSH」和「本機 Tailscale」狀態、`tailscale status` 的 Office peer 摘要、`tailscale ping` 的路徑與延遲，以及 `nc`／SSH 測試結果。
- 若看到 `78`，附中文錯誤原文、紀錄檔是否存在、權限及擁有者是否符合、JSON 是否可解析，以及哪個設定鍵改過。

請勿貼出私鑰、token 或其內容。日誌與狀態摘要可先遮蔽不必要的帳號、主機位址及本機完整路徑。
