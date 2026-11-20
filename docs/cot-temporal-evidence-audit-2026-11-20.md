# COT 時間證據與逐列前視驗收

盤點日期：2026-11-20。輸入只讀自正式 `data/cot`；沒有讀取行情或策略績效，也沒有修改正式 COT 資料。報告年度按 `report_date` 歸屬，市場與報表系列在週數統計中去重，但列數、系列及市場數另列。

## 固定輸入與逐列證據

- Base：`652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580`，2014–2023，共 521 個報告週、16,672 列；來源檔 9,383 個。2014–2022 去重為 469 週。
- 2013 warmup prefix：`afe25dc81cddf58d71c5d9a22c04fdde54d61f9ed4d0dc9d912fc11492c8774e`，52 週、1,664 列；只有 3 週有可用時間界，49 週未知並阻擋。
- Extension：`d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2`，2024–2026-11-10，共 150 週、4,800 列；來源檔 5,280 個。
- Live feed `abc217899055b2d0e8348a95d5d6a23a79565b079650f9be33e3dc79024f6dad`：固定 HEAD SHA `81b43dc2bc4ebdf5d66d2f5201c95581b255383262ce718e5dd3eb227d3efff3`，72 個不可變 release manifests、288 個 market row observations、9 個不同報告週。
- 正式 base 的 `PRELIMINARY-96b8887` 未納入統計。

每週有 32 個市場／系列列：Legacy futures-only 與 combined 各 8 個市場，TFF 各 7 個市場，Disaggregated（Gold）各 1 個市場。逐列 ledger 保存來源觀測原文、年度檔 SHA、raw row/version SHA、週頁或 Wayback proof、收條 SHA、footer／Memento／receipt 時刻及推導時間界。

## 報告週及時間可用性

「完整」表示該週快照中的每列都有保守可用時間界；「部分」是某些系列列仍未知。這是全報表快照的完整度，不替代策略所需的特定市場／系列資格判斷。

| 報告年度／資料層 | 去重週數 | 全列有時間界 | 部分或無界週 |
| --- | ---: | ---: | --- |
| 2013 warmup | 52 | 3 | 49 週未知 |
| 2014 base | 52 | 52 | — |
| 2015 base | 52 | 50 | 2 部分：06-23、07-07 的 TFF combined 各 7 列未知 |
| 2016 base | 52 | 52 | — |
| 2017 base | 52 | 52 | — |
| 2018 base | 53 | 53 | — |
| 2019 base | 52 | 52 | — |
| 2020 base | 52 | 52 | — |
| 2021 base | 52 | 52 | — |
| 2022 base | 52 | 52 | — |
| 2023 base | 52 | 52 | — |
| 2024 extension | 53 | 53 | — |
| 2025 extension | 52 | 52 | — |
| 2026 extension only | 45 | 44 | 11-10 全 32 列未知 |
| 2026 extension + pinned live | 45 | 45 | —；live 收條補足 extension 的 11-10 時界 |

2014–2022 合計 469 個不同報告週，其中 467 週所有 32 列均有時間界；兩個部分週只缺 TFF combined，其他已核資料不受該缺口影響。2013 prefix 有 52 週的數值列，但其中 49 週沒有發布時間證據，不得作可用歷史暖機。

Base 共 16,511 列有官方 `Updated` 日期、147 列有 Wayback capture 上界、14 列時間未知；沒有一列證明了 CFTC 官方精確首發時刻。Extension 有 4,768 列官方日期界及 32 列未知。Warmup 有 96 列官方日期界及 1,568 列未知。Live 的 288 個 UTC 時間是平台實際收件時刻，作可得時間下界，不標成 CFTC 首發時刻。

官方週頁靜態收條只證明原件保管和核值；它是在目前研究時擷取，不能延後或回填歷史可得時間。PRE 的 `created_at`／`updated_at` 是 PRE 寫入時刻，不作發布證據。日期精度依 `ny_next_session_open_v1`：footer 日期完整結束後，取其後第一個週日到週四紐約時間 17:00；此日期估計界在開盤時可用。Wayback Memento 不是官方首發時刻，另要求決策時間嚴格晚於 capture；live 另要求嚴格晚於可信收件時刻。未知列保持阻擋。

逐列索引摘要：Base 官方週頁索引 16,658 個可用 proof、10 個拒收（含 2015 無 footer／footer 早於報告日期及 2018-09-25 錯指 09-18 的 8 檔）；Wayback 索引 481 個 capture、5,867 個可用列證據、8,097 個 proof、30 個核值不符拒收。Base 與 extension 的已核 release indexes 均無 unresolved `revision_conflicts`。2018-09-25 正確週頁的 092918 原件已納入；錯誤 092518 原件仍列拒收。逐列證據及索引 SHA 見摘要 JSON 和 gzip ledger。

時間 oracle 逐列讀取 SHA 固定的原始週頁／Wayback HTML、配對 receipt 和來源索引，重新解析 `Updated` footer 與 Memento 時刻；live 逐列重驗 receipt、下載報告 SHA、footer 日期。預期 gate 只從這些 raw evidence 推導，沒有使用 native `_time_gate` 或 `_release_time_*` 計算。Exact 時刻僅接受明列的 verified precision；任何其他精度即使帶 `available_at_utc` 仍阻擋。全部估計列的 `release_time_status` 固定為「發布時刻保守估計」，footer／Wayback／live 差異由 `temporal_status` 與證據欄位保留。

Extension 與 live 有 288 個相同 `(report_date, report_type, series, market_code)` 鍵；288/288 數值和 `version_sha256` 完全一致，沒有需用修訂公告解釋的值差異。11-10 的 32 列在 extension 單獨資料仍是 unknown；只有收到該週的 live 官方原件收條後，extension+live timeline 才有時間界。歷史 extension 行與 live 收條分開保留。

## Native 前視與截斷驗收

Raw-evidence oracle 對每個有時間界的列，在 `gate−1µs`、`gate`、`gate+1µs` 查 native `as_of()` 並比較逐列選取結果；另直接比對每個 native gate、inclusive flag、status 與獨立推導值。日期界開盤時包含，Wayback／收件時刻相等仍不包含。`history()` 核對指定週版本，並確認 unknown 版本不會進入歷史序列。每層 target cardinality 與 raw identity 也逐一比對，無缺失鍵。結果：

- Base：16,658 列各三個界線 probe 全通過；14 列 unknown 保持不可用；3,124 次指定週 `history()` 核對通過。
- Extension：4,768 列各三個 probe 全通過；32 列 unknown 保持不可用；894 次指定週核對通過。
- Warmup：96 列各三個 probe 全通過；1,568 列 unknown 保持不可用；18 次指定週核對通過。
- Pinned live 對 base timeline：288 列各三個 probe 全通過、54 次 `history()` 核對通過。
- Pinned live 對 extension timeline：288 列各三個 probe 全通過、54 次 `history()` 核對通過。
- 冬／夏令時間、DST 轉換、週中延後、跨年、Wayback 同界嚴格性、同週修訂及 unknown 阻擋的政策 probes 全通過。
- Native gate 對 raw oracle：base 16,658、extension 4,768、warmup 96、live 對 base 16,946、live 對 extension 21,714 次比較全通過；row identity 分別驗證 16,672、4,800、1,664、288、288 個 target，缺失為 0。Unknown history 排除檢查分別通過 14、32、1,568 筆。
- 精度負控制：未標明 verified precision 的 `available_at_utc` 必須阻擋；verified exact instant 不要求 footer 日期。獨立一小時錯誤注入中，未修改 reader 的 control 通過，僅將 native 開盤改動一小時的版本被 raw gate、as-of 和 history 對帳拒絕（由 operator 隔離 fixture 驗證）。腳本內的 UTC 比較格式 control 只檢查時間比較正確性，不冒充 reader fault injection。

完整列 ledger：[`cot-temporal-rows-2026-11-20.jsonl.gz`](../data/cot/audits/4eb3630e1dea18da78d53aa08ba4d52ba9c50b35b2434968d17c06b0b6865f28/cot-temporal-rows-2026-11-20.jsonl.gz)。SHA-256 `4eb3630e1dea18da78d53aa08ba4d52ba9c50b35b2434968d17c06b0b6865f28`，7,434,758 bytes，23,424 records；canonical JSONL 每列一行，gzip mtime 固定為 0。

重建指令（輸入只讀，輸出只寫 `.cache`）：

```bash
/Users/mac/Projects/外匯交易系統/.venv/bin/python \
  scripts/audit_cot_temporal_oracle.py \
  --cot-root /Users/mac/Projects/外匯交易系統/data/cot \
  --out-dir /Users/mac/.codex/worktrees/research-a9/外匯交易系統/.cache/cot-temporal-audit-2026-11-20 \
  --live-head-sha256 81b43dc2bc4ebdf5d66d2f5201c95581b255383262ce718e5dd3eb227d3efff3
```

`--probe-only` 可單獨跑時區／邊界案例；`--skip-native-probe` 只重建逐列 ledger 與年週摘要。摘要 JSON 保存在本文件旁，含固定 manifest/index SHA 和每年精確列數。
