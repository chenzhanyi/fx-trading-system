# Mac→家裡 COT live feed 增量同步

## 範圍與信任邊界

`scripts/cot_sync_live_head.py` 只把 Mac canonical COT live feed 已經接收的 append-only release，同步到 `windows-mt4` 的 worker cache。它不擷取 CFTC、不建立或合併 feed、不改歷史 snapshot、不傳行情或策略/影子賬本。目的 feed 由 base SHA 推導，目的機只允許 `windows-mt4` 且必須 `research_enabled` 與 `market_cache_only`。

接收 helper `scripts/cot_sync_live_worker.py` 只允許寫入 `<worker root>/cache/cot/live/<feed-id>`。每次套用前會核對 bundle SHA、每份 release manifest、全部原件/收據 SHA 與大小、完整 append prefix；它先安裝不可變 release，再完整重驗候選 HEAD，最後在 live append lock 內以原子替換發布 HEAD。候選不符或傳輸中斷不會切換 HEAD。完整 bundle 驗證失敗時發送端清掉那個已完整傳輸的 bundle；SFTP 中斷留下的部分檔會在下次用 `reput` 接續。

## 使用

從正式 Mac checkout 執行一次同步：

```sh
PYTHONPATH=src .venv/bin/python scripts/cot_sync_live_head.py --once --host windows-mt4
```

正式 checkout 的 `config/settings.yaml` 決定 `data/cot`；驗收或非標準根目錄可明示 `--cot-root`。常駐輪詢只檢查 canonical HEAD，不會自行 poll CFTC：

```sh
PYTHONPATH=src .venv/bin/python scripts/cot_sync_live_head.py --follow --host windows-mt4 --interval-seconds 900
```

`--follow` 最短間隔 900 秒。應由操作者只啟動單一實例；程序遇暫時錯誤會落收據並在下一輪重試。此腳本不會安裝 worker backend 或自行建立背景服務。更新 backend 應在研究工作閒置時另行執行既有 `scripts/deploy_windows_client.py update-backend windows-mt4`；部署前須確保 extension 已存在於 `cache/cot/snapshots/<sha>/`。backend 更新不覆寫 cache、host config、舊影子/bridge/MT。

同步收據追加到 `.cache/cot-live-sync/sync-receipts.jsonl`。HEAD 相同時結果標為 `noop`，bundle bytes 與 release upload 數為零；有新資料時只打包 worker 缺少的 release suffix、其 CFTC 原件/收據與候選 HEAD。worker HEAD 若不是 Mac HEAD 的祖先，工具會拒絕同步，不會拼接不同 feed。

## 驗收

- `tests/test_cot_live_sync.py` 用獨立合成 COT cache 驗證 suffix bundle、損壞傳輸保持原 HEAD、正確重試、精確 HEAD 重現、重跑 no-op 與 `--follow` 暫時故障後重試。
- `.cache/cot-live-sync/actual-16-to-72-replay.json` 是以正式 Mac immutable COT 原件 SHA-verified 後，在隔離根重演 `10bc165f…`（16 releases）→`81b43dc2…`（72 releases）的結果；56 releases／280 source files／2,927,441-byte bundle。故意截斷 bundle 後舊 HEAD 未變；正確 bundle 套用後 HEAD bytes 與正式 Mac 完全相同。正式原件只作 read-only hardlink source，重演隔離 root 為 `.cache/cot-live-sync/replay-16-to-72/`。
- `.cache/cot-live-sync/formal-noop-receipts.jsonl` 記錄一次 read-only SSH HEAD/identity 核對：Mac 和 `windows-mt4` 均為 `81b43dc2…`、72 releases、零 bundle bytes、零 release files；沒有上傳 helper 或其他檔案，也未啟動常駐服務。
