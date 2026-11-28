# 驗收證據索引

以下為既有 PROGRESS.md 紀錄摘要，並非本次重新執行結果。功能證據基準 `7fc82d0`；實際適用差異及原始審查紀錄以 PROGRESS.md 與對應 Commit 為準。

| 證據 | 紀錄結果 | 已涵蓋 | 不涵蓋／限制 |
|---|---|---|---|
| WSL 隔離 E2E：`python3 -B scripts/testing/run_index_e2e_isolated.py` | 7 項通過 | 既有受控流程、啟動逾時、撤權及 Broker 死亡後 inert Docker 容器回收 | 建立回覆永久不明、daemon 失聯、Supervisor 死亡、正式 Worker 入口 |
| WSL 合成監督回歸：`python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p 'test_*.py' -q` | 122 項通過（含前次 118 項集合） | 合成子程序監督、身分解碼 | 不證明正式 Docker 監督、資料放行或實際部署 |
| Windows Launcher／Broker 單元 | 36 passed | stdin 截止修正相關行為 | 完整正式路徑；原指令及版本須查 PROGRESS.md |
| Architect／Security Reviewer | 限定複驗通過 | 各已審切片，含 inert Docker 回收 | 不代替最終整合審查；未解釋的在途撤權／逾時清理失敗仍須追蹤 |

## 使用規則

- 開始工作先對照目前 HEAD、受影響差異、依賴、執行環境、測試契約及已審安全邊界；任何一項變更可能使證據失效。無法確認適用性時重新執行必要測試。
- 指定案例的測試結果只代表局部驗證；不得作為完整 E2E 或安全放行證據。測試工具修改後須驗證參數解析、無匹配案例失敗、個別案例及完整回歸。
- 已知不穩定的安全測試不得以重跑通過代替根因處理。
- 新證據記錄日期、指令、Commit／差異、環境、結果、適用範圍、未涵蓋情境及重驗條件；保留原始 PROGRESS.md 歷史。
