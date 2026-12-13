"""主 K 線（master bars）：把所有行情來源合併成每品種一條、按時間逐分鐘發布且不可變的 M1。

設計見 docs/主K線設計-2026-12-10.md。模組分工：
- policy：讀 config/master_bars.yaml、算政策指紋；
- core：每個來源的 as-of 磁帶（SourceTape）與逐分鐘決策（decide / run_decisions）；
- estimate：所有來源都沒有整根時，估一次 ask 並凍結；
- store：落盤（日檔追加、前綴不可變、鏈式雜湊）；
- builder：單一寫者（檔案鎖），從 LiveStore 與接收端 source_empty 推進主 K 線；
- adapters：給影子／fx-next 的唯讀接入（serve 為 false 時逐字轉發舊路徑）。
"""
