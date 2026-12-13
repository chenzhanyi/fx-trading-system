"""工作站自治執行器（E1）：本機收行情、只追加寄件匣、Mac 拉取。本階段不涉及下單。

模組
- outbox.py  只追加、雜湊鏈的 JSONL 寄件匣（按 UTC 日期分段）
- server.py  只綁回環的收行情伺服器（沿用 bridge.httpd 的檢查）＋狀態埠
- runner.py  `fx edge run`：單實例、起兩個伺服器、定期工作、狀態檔
- follow.py  `fx edge outbox follow`：stdout 串流記錄、stdin 收 ack（經 SSH 給 Mac 用）
- pull.py    `fx edge pull`：Mac 端長駐拉取、驗鏈、鏡像、轉送 Mac 接收端
"""
EDGE_VERSION = "e1.0"
