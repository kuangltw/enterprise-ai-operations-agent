# 驗收證據索引

## 2026-11-29 M2-02 獨立審查後 P2 修正回歸

- 針對獨立審查發現修正 `index_systemd_parser.py`、`document_index_broker.py`、`run_index_e2e_isolated.py`、`test_index_e2e_isolated.py` 與 `test_document_index_broker.py`，並新增 `test_index_systemd_parser.py`（8 項單元測試）。
- 隔離 API 容器（`enterprise-ai-operations-agent-api:latest`）執行 `python -B -m unittest tests.test_index_systemd_parser tests.test_document_index_broker tests.test_document_index_launchers tests.test_document_index_worker -q`，**65 passed, 0 skipped**。
- WSL Docker `29.9.3` 執行 `python3 -B scripts/testing/run_index_e2e_isolated.py`，**8 passed, 7 skipped**（略過 7 項皆為 `E2E_SYSTEMD_PARSER=1` 專用測試）。因目前環境未安裝 `/var/lib/eaia-index-worker`、`/usr/local/libexec/eaia-index-parser-systemd` 與 `/usr/local/lib/eaia-index-parser/rootfs`，新增的 3 項正式 systemd 故障 E2E（負向 PDF、`activate()` 後在途撤權、`activate()` 後跨越硬截止）**尚待於目標或臨時 systemd 環境實測補齊**；既有 `01c4c79` 之 systemd 12 項與 Linux 核心防護 3 項紀錄保留為歷史基準。

## 2026-11-29 M2-02 結案回歸

- 以 `01c4c79` 為功能基準。移除 Docstring 後比較 `document_index_worker.py` 與 `document_index_launchers.py` 的 Python AST，並逐行比較 `pdf_parser.Dockerfile` 的建置指令，結果相同。PostgreSQL 測試僅移除檔尾空白行。其餘程式、Migration、Workflow 及部署設定與基準相同。
- WSL Docker `29.9.3` 執行 `python3 -B scripts/testing/run_index_e2e_isolated.py`，**8 passed、4 skipped**。略過項目只適用 systemd 部署，這次沿用 `01c4c79` 的完整 systemd 12 項及 Linux 核心防護 3 項證據，未重新安裝臨時 systemd 環境。
- Windows 於 `apps/api` 執行 `python -B -m unittest tests.test_document_index_broker tests.test_document_index_launchers tests.test_document_index_worker`，**56 passed、1 skipped**，略過為 Linux 專用案例。目標正式部署與整分支高風險複驗依 [M2-02 驗收紀錄](../testing/ACCEPTANCE.md#10-m2-02-索引-worker-與-pdf-解析驗收2026-11-29)。

## 2026-11-29 正式 systemd Parser 與 Worker 入口

- WSL Ubuntu x86-64、systemd `255.4-1ubuntu8.18`、cgroup v2、Docker `29.9.3`。`python3 -B scripts/testing/run_index_e2e_isolated.py --systemd-parser` **12 passed**，實測空白 PostgreSQL 升級至 `0016` 與重跑冪等、合成 MinIO 及 `run_job()` 寫回含頁碼的 Chunk。測試另涵蓋 READY 後撤權零 PDF、啟動後剩餘期不足拒絕、Broker 真實 SIGKILL 後新 Worker 封鎖、管理觀察遺失後保留 unknown 及精確程序群回收。原 Docker 專用案例留作回歸。
- Linux guard 單元 **3 passed**，涵蓋核心 `SIGKILL` 期限、已逾期拒絕，及 fork、exec、timer 變更與傾印設定的拒絕。Windows Broker／Launcher／Worker 單元 **56 passed、1 skipped**，含無部署組態與錯誤型別在領用前拒絕。
- 實際單元在 READY、未放行 PDF 時，獨立從 `/proc` 與 cgroup 觀察到一個非特權 task、無 capabilities、`NoNewPrivs`、seccomp、獨立 net／mount／IPC namespace、唯讀根目錄、僅三個 stdio fd、無 Docker／systemd 管理 socket 或 Worker 狀態目錄。`memory.max` 為 256 MiB，`memory.swap.max` 為 0，`pids.max` 為 32，`cpu.max` 為單核等效上限。固定 helper 及執行根目錄的父路徑由 root 擁有且群組／其他人無寫入權。
- Manager 故障測試切斷 Broker 的查核，核心期限另在無 manager 的單元測試中驗證。沒有停止宿主 PID 1，也未動用目標正式環境或其服務帳號。

## 2026-11-28 Worker 組態與 MinIO 父程序防護

- MinIO 閘門已提交 `0dd4120`，正式 Worker 未啟用。Linux 子程序防護測試 10 項通過，含真實父程序死亡；Windows 10 項測試中 9 項通過、Linux 專用 1 項略過。Broker 單元 11 項通過。架構與安全獨立審查限定此增量可提交；Python 啟動及設定訊號前建立執行緒退出仍未受此增量保證。
- Worker 組態與 Session 所有權修復提交 `6fd7e74`；Windows Broker 13 項、Worker 18 項通過。WSL 隔離 `run_index_e2e_isolated.py -k 'upload_fetch_networkless_parse_writer or fetch_revocation_after_ready or in_flight_revocation'` 為 3 passed、5 deselected；架構與安全獨立差異複驗通過，僅涵蓋仍停用的整合增量，不能視為完整驗收。
- systemd 的實際合成程序群實驗及部署規劃見 [M2-02-COMPOSE-INTEGRATION.md](M2-02-COMPOSE-INTEGRATION.md)。此實驗不證明 Docker 清理或 Parser 原硬截止。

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

## 正式 MinIO 啟動授權

- WSL `python3 -B scripts/testing/run_index_e2e_isolated.py -k 'upload_fetch_networkless_parse_writer or fetch_revocation_after_ready or in_flight_revocation'` 為 **3 passed、5 deselected**。包含真 MinIO 下載與寫回、真 PostgreSQL 剛 READY 即撤權時子程序啟動環境及參數無憑證、零 TCP 連線、取消租約且無活躍 permit，以及既有在途 Parser 回收。
- Windows Broker 單元 **11 項通過**；下載通道新單元 **5 項通過**，涵蓋重複鍵、錯 challenge、無效長度／型別、EOF、時鐘逾時、送出失敗不重送、讀取器建構失敗與清理未知保留。既有 Launcher 單元先前 **25 通過、1 Linux 專用略過**，僅重驗受後續差異影響的案例。
- 正向案例曾因 WSL 隔離輸入的原生套件和系統版本混用失敗，改為使用同一可信安裝目錄後通過。暫時診斷已移除。未以此證明父程序永久失聯、Docker 未終結請求或正式 Worker 已通過。
