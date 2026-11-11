"""策略生成編排：把導入的思路說明經「寫規則單 → 裁定 → 寫實現 → 抽查 → 凍結」做成策略。

三個角色各由一次無頭的 `claude -p` 完成，系統 prompt 直接取自 `docs/策略生成/系統prompt.md` 的對應章節；
每次調用都在一個隔離的臨時工作目錄裡跑，只放進這個角色可以看的文件，權限清單只放行這個角色要做的事，
它能運行的 python 命令再套一層操作系統沙盒（macOS sandbox-exec）。結果由後端自己跑 lint / verify 判定，
並且只把白名單裡的產出文件拷回倉庫。

- prompts.py   系統 prompt 章節、任務說明
- sandbox.py   python 包裝腳本與沙盒規則
- claude.py    命令行參數、權限設置、環境變量、運行與進度解析
- questions.py 未決問題解析、裁定文件
- state.py     流程狀態文件、導入
- tools.py     lint / verify / sample / freeze、git 提交
- flow.py      狀態機與任務隊列
"""
