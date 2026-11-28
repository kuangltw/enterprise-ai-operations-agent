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

## 2026-11-28 隔離 E2E 選擇參數

GitHub `dev/m2-02-wip` 核對為 `700d641`。選擇參數差異為 `6e26359`。原生 Windows Python 驗證 8 個解析案例，涵蓋預設、選擇式及拒絕任意 pytest 選項。

| WSL Docker 指令（共用前綴 `python3 -B scripts/testing/run_index_e2e_isolated.py`） | 實測 |
|---|---|
| `-k independent_supervisor_reaps_inert_docker_create_after_broker_death` | exit 0，1 passed、6 deselected，標註局部 |
| `-k m2_no_case_should_match_38a590` | exit 5，7 deselected，未吞掉零案例的失敗 |
| 無參數 | exit 0，7 passed，標註完整 |

已審查 runner 的固定 pytest 檔案、參數界線、局部標註、回傳碼及外層清理。使用獨立暫存索引重建 `6e26359` 的單檔差異，執行 repo 的 pre-commit Hook，Gitleaks 8.30.1 掃描通過。此輪只驗證工具行為，正式功能仍沿用 `7fc82d0` 的適用證據。變更 runner、隔離環境或驗收契約時，重驗受影響範圍。

## 2026-11-28 正式 MinIO 下載的強制清理

- WSL 合成子程序持有原 `multiprocessing.Value` 共享鎖時被 SIGKILL，父程序有界取鎖逾時，重現舊 `discard()` 可無限等待的條件。改用子程序單寫的 `RawValue`，父程序確認退出後讀取／清零。清理不明即保留強參照，阻止緩衝區重用與本程序新下載，拒絕採納結果。
- Windows Broker 單元 11 項通過；WSL Launcher 的 `MinioFetchHandleTests` 6 項通過，包含真實 SIGKILL 後清零與未確認退出時保留所有權。加強後的強殺案例另執行單項通過；只在獨立測試程序替換回同步 Value 時，同一案例按預期超過 8 秒上限並失敗，未修改工作樹。
- WSL `python3 -B scripts/testing/run_index_e2e_isolated.py -k 'upload_fetch_networkless_parse_writer or in_flight_revocation'` 為 2 passed、5 deselected。這次只重驗受影響的成功下載及在途回收，不重跑未受影響案例；選擇參數的 7 項完整測試發生在此修正前。
