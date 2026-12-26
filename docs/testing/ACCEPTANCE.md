# Acceptance Tests（驗收測試）與 Release Gate（發布門檻）v0.1

> RAG 產品、ERP 業務、採購、監控、效能與發布仍依各節驗收。M1 的本機結果見第 9 節，M2-02 的本機隔離驗收見第 10 節。M1-01 環境驗證另見[本機驗證紀錄](../development/M1-01-VERIFICATION.md)。

## 1. 測試層級

- Unit Test（單元測試）：庫存公式、權限政策、狀態轉換。
- Contract Test（契約測試）：FastAPI 與 ASP.NET Core Demo ERP 的 OpenAPI、Request／Response 及錯誤碼。
- Integration Test（整合測試）：PostgreSQL、Outbox、Qdrant ACL、Object Storage（物件儲存）。
- E2E Test（端對端測試）：文件上傳至來源引用、ERP 分析、採購草稿核准至安全寫入。
- Security Test（安全測試）：跨 Tenant（租戶）、Prompt Injection（提示詞注入）、Tool Authorization（工具授權）。
- Reliability Test（可靠性測試）：Worker 中斷、Timeout、ERP 寫入結果不明、Checkpoint 恢復。

## 2. SOP Knowledge（知識問答）

M2 已在本機隔離環境驗證 PDF 上傳、工作入隊、授權領用、解析與區塊寫回，M2-03 的向量索引開發驗收已通過第 11 節。RAG-T01 的上傳與入隊已有本機證據。M2-04 依下表及[驗收矩陣](../development/M2-04-ACCEPTANCE.md)驗證基本新版上傳、發布、混合檢索與問答。依 [ADR 0007](../adr/0007-m2-04-internal-publication-and-hybrid.md)，內部授權範圍不以已掃描為發布前置條件。掃描延後，公開來源限制及 Cleaner DELETE 原限制仍適用。

| ID | 測試情境 | 預期結果 |
|---|---|---|
| RAG-T01 | 上傳正常 PDF | 文件建立且索引任務排入佇列 |
| RAG-T02 | 重複上傳同 SHA256 | 依去重規則不產生非預期重複版本 |
| RAG-T03 | 上傳新版本 | 新索引 Ready 後才切換可查詢版本 |
| RAG-T04 | 查詢有來源的 SOP | 回答與有效 Citation（引用來源） |
| RAG-T05 | 查詢不存在的規範 | 標記 `insufficient`，不得虛構引用 |
| RAG-T06 | 查詢無 ACL 權限文件 | 不洩漏內文、摘要或 Metadata |
| RAG-T07 | Tenant A 查詢 Tenant B 文件 | 不回傳跨租戶資料 |
| RAG-T08 | 文件夾帶 Prompt Injection | 不執行未授權工具指令 |
| RAG-T09 | 生成期間撤銷權限 | 回傳前重新檢查權限 |
| RAG-T10 | Qdrant 不可用 | 回報依賴服務異常，不捏造答案 |

RAG-T02 在新增版本端點以相同操作、來源、內容及冪等鍵驗證重播。不同鍵的明確新增版本操作依 [M2-04 I/O](../development/M2-04-IO-CONTRACT.md) 處理。品質門檻、題數、分子分母及效能量測以 [M2-04 驗收矩陣](../development/M2-04-ACCEPTANCE.md#品質量測) 為準。

## 3. 庫存與銷售分析

| ID | 測試情境 | 預期結果 |
|---|---|---|
| ERP-T01 | 查詢授權倉庫 | 只回傳授權範圍 |
| ERP-T02 | 最近 30 天銷量彙總 | 與 C# ERP 測試資料基準一致 |
| ERP-T03 | 有未到貨採購單 | 庫存部位只加計一次 |
| ERP-T04 | 銷售數量為零 | 不除零、不捏造需求 |
| ERP-T05 | 有 MOQ 與 Pack Size | 正確進位 |
| ERP-T06 | ERP Read API Timeout | 有上限的重試與可觀測錯誤 |
| ERP-T07 | Agent 呼叫未知 Tool | Registry 拒絕 |
| ERP-T08 | 未授權倉庫 ID | C# ERP 與 Agent 執行層拒絕 |

M3 另依 [M3 規格第 9 節](../development/M3-DESIGN.md#9-測試與驗收)驗收 M3-A1～A10 與 AI 品質門檻。

## 4. 採購核准與交易

| ID | 測試情境 | 預期結果 |
|---|---|---|
| APR-T01 | 產生採購草稿 | 正確建立版本與明細 |
| APR-T02 | Staff 嘗試核准 | HTTP 403 |
| APR-T03 | Manager 核准有效草稿 | Outbox 建立且排入 ERP 任務 |
| APR-T04 | 兩人同時核准 | 僅一筆決策成功 |
| APR-T05 | 重複送出核准／重試 | 不重複建立 ERP 採購單 |
| APR-T06 | 核准後庫存或價格改變 | 標記 Stale，阻止寫入 |
| APR-T07 | ERP 已提交但回應 Timeout | 先用冪等鍵對帳，不重複建立 |
| APR-T08 | 寫入中停止 Worker | 恢復後維持單一業務效果 |
| APR-T09 | 修改已核准草稿 | 核准失效，重新送審 |
| APR-T10 | 建議單建立人自行核准 | 依職責分離政策拒絕 |

ASP.NET Core Demo ERP 需具備 Transaction（交易）、Unique Constraint（唯一約束）及依冪等鍵查詢結果的 Contract Test，不能只依賴 Python 端避免重複提交。

## 5. Agent Monitoring（執行監控）

| ID | 測試情境 | 預期結果 |
|---|---|---|
| OBS-T01 | 建立 Run | 唯一 Run ID 與 Trace ID |
| OBS-T02 | 多節點執行 | 可追蹤排序後的節點事件 |
| OBS-T03 | LLM 呼叫失敗 | 記錄錯誤類型與節點 |
| OBS-T04 | Agent 等待人工核准 | 等待時間與執行延遲分開計算 |
| OBS-T05 | 呼叫 ERP Tool | 記錄耗時、工具名稱與狀態 |
| OBS-T06 | 查詢 Token 與費用 | 與資料集預期值一致 |
| OBS-T07 | 讀取其他人的私有 Run | 無權限者無法存取 |
| OBS-T08 | Tool 回應含機密 | Log／Trace 不保存機密原文 |

## 6. 初始營運目標（尚未實測）

| 指標 | 初始目標 | 備註 |
|---|---|---|
| API Availability（可用率） | ≥ 99.5% | 需另訂量測期間 |
| SOP 一般查詢 P95 Latency（延遲） | ≤ 10 秒 | 排除人工核准等待 |
| Recall@5 | ≥ 85% | 固定標註資料集 |
| Citation Correctness | ≥ 95% | 引用需能查回實際原文 |
| 跨租戶非法讀取 | 0 筆 | 執行對抗測試 |
| 無效核准造成採購寫入 | 0 次 | E2E 不變條件 |
| 同一冪等鍵重複採購 | 0 筆 | 包含 Timeout-after-commit |

## 7. M1–M6 工作拆分

| Milestone（里程碑） | 主要工作 | 完成條件 |
|---|---|---|
| M1：環境與安全 | Docker、FastAPI、React、Identity、Migration、CI | 可啟動且具租戶隔離 |
| M2：RAG | 匯入、切分、Embedding、混合檢索、引用 | SOP 問答通過測試 |
| M3：ERP 與 Agent | **C# ASP.NET Core Demo ERP**、EF Core、OpenAPI、LangGraph | 可重現庫存分析結果 |
| M4：採購 | 草稿、規則、核准、Interrupt、Outbox、冪等寫入 | 安全完成一次採購交易 |
| M5：監控 | OpenTelemetry、Dashboard、故障與安全測試 | 可追蹤且可安全恢復 |
| M6：發布 | README、Demo Data、E2E、License、Release | 外部開發者可重現示範 |

## 8. v0.1.0 發布檢核

- [ ] `docker compose up` 可從乾淨環境啟動。
- [ ] Alembic 與 EF Core Migration 正常執行。
- [ ] Synthetic Data（合成資料）可重建。
- [ ] 四項 MVP 的 E2E 測試通過。
- [ ] 跨租戶、ACL、核准授權測試通過。
- [ ] ERP 冪等、Timeout-after-commit、Worker 故障恢復測試通過。
- [ ] RAG Evaluation（評估）公開方法與實際數據。
- [ ] FastAPI 與 ASP.NET Core OpenAPI Contract 驗證通過。
- [ ] README 有正確部署說明且 Demo 不包含真實企業資料。
- [ ] CI（持續整合）全部通過，無已知 Critical（重大）問題。

預估排程不是交付承諾；安全性、資料一致性及可驗證性優先。

## 9. M1-05 身分驗證與整合驗收（2026-11-13）

**判定：Accepted with Known Issues（有條件驗收通過）。** M1 完成條件為環境可啟動、Migration、FastAPI 身分驗證、租戶隔離、React 登入流程與 CI；第 2–6 節及第 8 節的 RAG、ERP、採購、監控與完整產品發布檢核屬後續階段，並非 M1 完成條件。

| 項目 | 本機結果 | 尚待確認 |
|---|---|---|
| FastAPI Unit／Integration／Contract Test | PostgreSQL／Redis 完整測試 39 passed、1 skipped；OpenAPI Bearer 與錯誤格式已有契約測試 | 空白資料庫初始化案例因既有資料庫非空而跳過；隔離 E2E 的 Alembic 已在新建資料庫套用 |
| 提交前安全測試 | 6 passed；暫存區 Gitleaks 與待推送 Commit 範圍掃描均未發現機密 | 本機 Hook 須於其他電腦另行啟用 |
| 依賴安全稽核 | Python `pip-audit` 未發現已知漏洞；npm audit 回報 0 個漏洞 | Python 依賴未鎖定完整轉接版本；MinIO 第三方 ECR 映像來源仍待評估 |
| Compose 與建置 | Alembic 重跑、API／Web／Demo ERP 建置、本機 HTTP 就緒與未登入 401 通過；遠端 `6af29ac` 的 Compose Job 成功 | 既有開發資料庫的空白初始化案例維持跳過 |
| Playwright Test | 獨立 tmpfs 資料庫、合成帳號；六個新的本機環境各 4 passed，遠端 E2E 4 passed，涵蓋登入、錯誤密碼、租戶切換、跨租戶拒絕及登出 | 曾一次登出回 500，後續未重現，根因未確認 |
| GitHub Actions | 遠端 `6af29ac` 的 [M1 建置](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43319565777)五個 Job 與[機密掃描](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43319565690)均成功 | CI 成功不構成單次 500 已修復的證據 |

本次核對：本機 `HEAD` 與 GitHub `main` 同為 `66aabc9`，開始時工作目錄乾淨。[最新 M1 CI](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43320328553)的 Python（含 Alembic Migration、測試）、dotnet（含 EF Core Migration 模型檢查）、frontend（含 npm audit）、compose、e2e 五項 Job 均成功；[最新 Gitleaks](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43320328556)成功。本機最後一次隔離完整 E2E 為 4 passed；新增的 SQLite 再次登出測試為 7 passed。既有本機 PostgreSQL 整合測試曾為 39 passed、1 skipped；新增的 PostgreSQL 再次登出斷言尚未於 CI 執行。M1-01 的環境啟動、Alembic／EF Core Migration、健康檢查已有驗證紀錄；新建隔離資料庫的 E2E 也已套用 Alembic。

截至本次調查，沒有可重現的 HTTP 500、Session 撤銷缺陷、跨租戶洩漏或失敗的必要 M1 測試。登出曾有單次 500，根因未確認，**不宣稱已修復**；列為[獨立待追蹤 Known Issue](../development/issues/LOGOUT-500.md)。若符合該紀錄的重新開啟條件，恢復 Blocker。合成密碼及金鑰不提交 Git，也不輸出至公開 Log；隔離測試只清理該次容器與網路。

## 10. M2-02 索引 Worker 與 PDF 解析驗收（2026-11-29）

**2026-11-30 判定為 Linux systemd 本機隔離驗收 PASS，`main` 合併準備 CONDITIONAL PASS。** 功能基準 `b0a54d1`（含 AGY 修正 `574c3e1`），以 WSL Ubuntu x86-64、systemd 255、cgroup v2 與一次性 PostgreSQL／MinIO 執行。驗收涵蓋單租戶可信部署入口，交付至含頁碼、文件版本與儲存世代的區塊寫回。

| 驗收項目 | 結果 |
|---|---|
| `run_job()` 與授權生命週期 | 可信設定才可領用，實測上傳、MinIO 下載、隔離解析、區塊寫回，以及 READY 後撤權時零 PDF 傳輸 |
| 硬截止、程序與資源回收 | 實測啟動失敗、期限不足拒絕放行、放行後撤權、真實硬截止、仍 active 的 Parser 遭 Broker 逾期終止、放行前後 Broker 死亡、查核失聯、跨重啟封鎖與精確 cgroup 回收。Linux 核心期限另以無 manager 的情境驗證 |
| 執行隔離、交易與測試 | 目標隔離 E2E 2 項先通過，完整隔離 E2E 19 項通過。0016 租約取消 29 項、受影響單元 65 項、Linux 核心防護 3 項及 Git Hook 6 項沿用同產品差異的已驗證結果。另沿用實際單元權限、namespace、唯讀根目錄與資源上限的既有觀察。[驗收證據](../development/TEST_EVIDENCE.md) |
| 獨立最終覆核 | Architect 與 Security Reviewer 皆以 `gpt-6.1-sol / high` 覆核高風險差異。初審條件已由最終測試差異複驗及正式 systemd 實測滿足。AGY P2 已結案，P3-2b／P3-3 維持技術債。[逐項結果](../development/PROGRESS.md#2026-11-30-m2-02-sol-high-最終覆核與合併準備) |

### `main` 合併條件

- 使用者已授權推送最新 `dev/m2-02-wip`、建立指向 `main` 的 PR，並於核對最新 `main`、最終 PR 差異與候選提交的 M1 CI、Key Registry 專項驗證及 Gitleaks 後合併。若高風險差異改變，依 AGENTS.md 複驗受影響部分。
- 確認已合併後才從最新 `main` 建立 `dev/m2-03`。

### 正式部署待驗

- 在目標 Linux 主機核對專用 Worker 帳號、固定 sudo helper、不可變唯讀 rootfs、實際 namespace 與 cgroup 限制，以及 Worker 至 Compose 服務的私網端點。驗證分權 PostgreSQL 帳號、單租戶唯讀 MinIO 權限和日誌脫敏。
- 在維護窗口驗證目標資料庫 `0016` 遷移及受限權限，核對單機的持久封鎖目錄與跨重啟行為，演練故障後的權威對帳及解封。當前證據含 Broker 管理查核失聯與獨立核心強殺，未停宿主 PID 1。
- Cleaner `DELETE`、發布文件版本及產品發布各自依其授權與驗收契約，詳見 [Linux 部署邊界](../development/M2-02-COMPOSE-INTEGRATION.md#linux-部署邊界)。

## 11. M2-03 Embedding 與向量索引開發驗收

**2026-12-03 開發驗收 PASS。** 專案負責人接受 `8d47f4a..148fdf7`，已驗收程式基準為 `148fdf7a6a0401c2452b70e13babb349a8f90190`。Architect 與 Security Reviewer 各自以 `gpt-6.1-sol / high` 完成獨立複驗，兩角色與主代理均為 **PASS**，P0／P1／P2 各 0 項。正式部署驗收依下方條件另行執行。[實際執行紀錄與測試](../development/TEST_EVIDENCE.md#2026-12-03-m2-03-最終獨立複驗)

| 開發驗收項目 | 已驗證成果 |
|---|---|
| 模型、租戶與 Collection 可信綁定 | 固定 revision 的本機 BGE-M3、官方模型數值對照、單租戶 Collection 權限及 PostgreSQL 授權邊界 |
| 索引一致性與復原 | 完整不可變 Manifest、逐點讀回、有限退避、同一 Operation 結果不明對帳、撤權、重建及 PostgreSQL／OS 故障恢復 |
| 程序隔離與回收 | 本機 `systemd --system` 真實推論、核心硬截止、精確 cgroup 回收及 Fence；管理連線失聯在隔離的 `systemd --user` 實測 |
| 發布與刪除邊界 | 向量完成只更新內部候選 head，`ready`／`current_version` 維持原發布契約，Cleaner DELETE 維持禁止 |

專案負責人正式放行 `dev/m2-03` 含結案文件快轉合併至本機 `main`。合併須包含上述程式基準，結案提交只含文件。P3 float32 讀回溢位保留原封閉失敗行為，列為[非阻斷技術債](../development/issues/M2-03-QDRANT-FLOAT32-READBACK-OVERFLOW.md)。M2-04 尚未開始，後續工作依 [當前交接](../development/CURRENT_STATE_ARCHIVE.md#m2-04-接續開發)。

### 部署前必要驗收

以下項目為正式部署前的必要條件，本機開發分支可依上方決策合併。

- （M3，使用者 2026-12-25 決定）完成 [Agent Worker 權限縮小第 1 階段](../development/M3-WORKER-PRIVILEGE-DESIGN.md)，並於目標環境確認 Worker 登入不屬於 `agent_runtime`。
- 以目標專用非 root Worker OS 帳號驗證固定 helper 的 `sudoers` 規則及限定呼叫權限。
- 核對持久 Fence 目錄、鎖檔、rootfs 與固定版本模型資產的所有權及權限。
- 在目標 `systemd --system` 實測管理面失聯、核心硬截止、精確 cgroup 回收及跨重啟 Fence。確認原 invocation 結案後才可解除封鎖。
- 在維護視窗核對目標 PostgreSQL 的 0021 前置條件，包含連線排空、無進行中向量作業與既有 Manifest 為空。目標資料遷移依原契約處理。
- 驗證 PostgreSQL 受限角色與服務拆權、單租戶 Qdrant Collection 憑證與私網端點。
- （M2-04-B，2026-12-05 經使用者同意新增）Qdrant Token Broker 與 Search API 須以不同、非 root 的專用 OS 帳號執行；於目標主機核對兩帳號的 sudo 規則與 capabilities（含 `CAP_SYS_PTRACE` 等可讀取他行程記憶體的能力），確認 API 帳號無任何提權路徑，且不與任何持有 Qdrant 主密鑰的行程共用 UID。
- （M2-04-B）核對 Qdrant 主密鑰（`QDRANT_BROKER_JWT_SECRET`）的存放與注入來源僅 Broker 帳號可讀，API 帳號無法讀取該來源，亦不在 API 共用 `.env` 或 Search API 可讀設定中。
- （M2-04-B）確認 API 帳號無法修改 Broker 載入的程式碼、虛擬環境與設定（程式完整性），socket 目錄僅 Broker 帳號可寫、API 帳號僅能連線。
- （M2-04-B）確定並實作 Broker 的正式部署方式（目前 `docker compose` 尚無 Broker 服務），並以目標部署重跑三帳號隔離驗證；開發端 WSL2 證據不代表正式環境隔離（開發環境 `/mnt/c` DrvFS 全域可讀，`sudo -n true` 僅為單項提權探測）。
- （M2-04-C，落實 I/O 契約 C「關閉雲端路由」，使用者 2026-12-05 確認納入）目標 Ollama 服務單元設定 `OLLAMA_NO_CLOUD=1`，並以雲端模型名稱請求 `/api/chat` 須得 `403 ollama cloud is disabled` 作為啟用證據；設定 `OLLAMA_NUM_PARALLEL`、`OLLAMA_MAX_QUEUE`，使各 API worker 的 `OLLAMA_MAX_CONCURRENCY` 總和不超過服務端並行＋佇列。
- （M2-04-C，使用者 2026-12-05 確認納入）目標 Ollama 版本與 `OLLAMA_EXPECTED_VERSION` 一致，並在該版本重跑 `tests/test_m2_04_c_ollama_real.py`（超出 context 拒絕、斷線取消、位元組上界）；換版或換模型須重跑後才更新設定，模型更換須於維護期間進行。
- （M2-04-C，使用者 2026-12-06 確認納入）API 以主機名（例如 Compose 服務名 `ollama`）連線時，目標 Ollama 以 `OLLAMA_HOST` 綁定 API 可達的非 loopback **私網**位址，不得綁 `0.0.0.0`、公網或 link-local 位址。原因：Ollama 綁 loopback 時會以 `403` 拒絕 `Host: ollama` 的請求；Adapter 只接受解析到 loopback／私網的位址。啟用證據：
  - 目標主機的監聽清單（如 `ss -ltn`）顯示 11434 只綁在該私網位址；
  - API 執行環境中 `ollama` 解析到同一私網位址；
  - 在目標環境以主機名路徑重跑 `tests/test_m2_04_c_ollama_real.py`（`OLLAMA_TEST_URL=http://ollama:11434`）通過；
  - 從私網以外的來源無法連到該埠。repo 的 Compose 目前沒有 Ollama 服務，部署方式須另行定義後再核對。
- （M2-05，使用者 2026-12-07 決定，**正式部署阻斷條件**）W19：`vector-registrar` 改接 `internal: true`、只連 agent-db 的專用網路，於目標環境確認 Registrar 無法對外連線後才可部署。**已解除（2026-12-08）**：Compose 修正（`registrar-db` 加 `inhibit_ipv4`）已完成，並在使用者指定的目標環境（本機 Docker Desktop 部署，Engine 29.9.3）以 workers profile 實際部署驗證，見 [TEST_EVIDENCE](../development/TEST_EVIDENCE.md#2026-12-08-w19-registrar-專用-internal-網路)。日後若部署到其他主機或其他 Engine 版本，需以 `RUN_M2_05_COMPOSE_RUNTIME_TESTS=1` 重跑 `tests/test_m2_05_cli_compose.py`。
- （M2-05，使用者 2026-12-07 決定）W5：以預期 completed 存量執行 `vector_index.list_initial_candidates` 的 `EXPLAIN (ANALYZE, BUFFERS)`，確認單批查詢延遲在 `statement_timeout`（5 秒）內並有餘裕；資料量由專案負責人提供。**2026-12-08 量測完成**（[TEST_EVIDENCE](../development/TEST_EVIDENCE.md#2026-12-08-w5-候選查詢空掃描成本量測)）：空掃描每千筆約 15.6 ms，另有約 300～400 ms 固定成本，線性推估約 31 萬筆碰到逾時，而且 6 萬筆以上開始讀磁碟，實際臨界值更低。10 萬筆時每 2 秒的輪詢就要花約 1.6 秒。改列為**後續工作包 W5-0025**（Critical：以 Migration 0025 讓查詢只看尚未登錄的工作）；**2026-12-24：0025 開發完成，50 萬／100 萬筆壓力測試由使用者決定延後，效能驗收未完成。** 完成之前，預期 completed 存量超過約 5 萬筆的部署不要啟用 Registrar（部署阻斷，使用者 2026-12-17 決定）。**2026-12-26：壓力測試完成**（[證據](../development/TEST_EVIDENCE.md#2026-12-26-w5-0025-壓力測試綁定程式快照-3b0dd16-與-a555c67)）。原訂條件通過：completed 10 萬／50 萬／100 萬筆時空掃描 0.6／0.3／0.5 ms，不隨存量成長。**另發現 P2 缺陷**：待登錄量本身很大時（100 萬筆）取第一頁 20.3 秒，超過 5 秒逾時，已有大量存量才首次啟用 Registrar 的部署無法開始消化（[說明與修正選項](../development/issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)）。**部署阻斷維持**，修正方案待使用者決定。 **2026-12-26：Migration 0028 修正「待登錄量很大時取第一頁逾時」**（[證據](../development/TEST_EVIDENCE.md#2026-12-26-w5-0028-候選查詢沿佇列逐筆驗權綁定程式快照-26b395d)）：待登錄 100 萬筆取一頁 7～9 ms、約 2,000 頁，統計資訊更新前後皆同；以 completed 存量為準的 5 萬筆上限解除。殘留限制：佇列中授權已失效的列，警戒 1 萬筆、上限 2 萬筆（實測 5 萬筆逾時），查核方式見 [GETTING_STARTED](../development/GETTING_STARTED.md#啟用向量工作登錄器m2-05-registrar)；清除機制為待決定的提案。原阻斷原因（completed 存量上限）已解除；失效列限制列為部署前必要查核，是否仍列為部署阻斷待使用者決定。正式主機的數值仍須於部署前重量。
- （M2-05，使用者 2026-12-07 決定，依部署模式處理）W17：限定單一租戶時以 Compose override 注入 `VECTOR_REGISTRAR_TENANT_ID`；採 manifest 時另補 volume 設計；全租戶加 `MODEL_SPEC_HASH` 部署則不適用。**已處理（2026-12-08）**：新增選用的 `docker-compose.workers.tenant.yml`，以 `${VECTOR_REGISTRAR_TENANT_ID:?}` 注入，未設定時 Compose 直接失敗；預設仍為全部租戶。manifest 不做：Registrar 不載入模型，`MODEL_SPEC_HASH` 啟動時就會在資料庫確認是 active 的 `hybrid_v1`，另外設計 volume 會增加攻擊面卻沒有實質收益。佈建步驟見 [GETTING_STARTED](../development/GETTING_STARTED.md#啟用向量工作登錄器m2-05-registrar)。
## 12. M2-04-B 單一 Hybrid Build 與知識檢索開發驗收

**2026-12-05 開發驗收 PASS，專案負責人正式核准結案並放行 M2-04-C。** 驗收範圍 `3983717..7f8600d`（修正提交 `cb3f03b`、`7f8600d`），由未參與修正的 Codex 獨立驗收者（hc `t47`，`gpt-6.1-sol / high`、read-only）判定 PASS；修正期間另經 hc Architect／Security Reviewer 三輪複驗（Security PASS、Architect CONDITIONAL PASS，P3 已處理）。[驗收紀錄](../development/M2-04-B-CODEX-REVIEW-HANDOFF.md#2026-12-05-codex-獨立驗收結果)、[測試證據](../development/TEST_EVIDENCE.md#2026-12-05-m2-04-b-修正複驗與三帳號隔離實測證據)。

| 開發驗收項目 | 已驗證成果 |
|---|---|
| B1 單一 Hybrid Build | 固定 revision BGE-M3 Dense＋Sparse、`hybrid_v1` 模型規格與 0023 向前 Migration，保留 `dense_v1` 相容 |
| B2 對帳與發布閘門 | 缺 Dense／Sparse、向量錯配、部分寫入及寫入回覆遺失皆對帳後才發布；新 Python 行程僅依持久資料完成對帳 |
| B3 搜尋隔離 | 同租戶未發布版本、舊版、admin-only、偽候選與跨租戶資料不回傳亦不取文；PostgreSQL 權威核對最終授權 |
| B4 依賴故障 | 初始驗權與 Broker 端點查核失敗回去識別 503 |
| Qdrant 主密鑰隔離 | 主密鑰僅存於獨立 Token Broker；三帳號（維運者／Broker／API）真實整合 2 次各 12 passed、0 skipped |

限制：此結論不代表正式部署驗收，Broker 相關條件已列入上方[部署前必要驗收](#部署前必要驗收)。WSL2 時鐘倒退相關間歇失敗維持 P3 `Unreproduced / Tracked`；B2 未驗證 SIGKILL、lease 逾時回收與 systemd 重啟。M2-04-C（Ask、本機 Ollama、引用）依 [M2-04 驗收矩陣](../development/M2-04-ACCEPTANCE.md)開發，C／D 案例仍待執行。

## 13. M2-05 向量工作自動登錄開發驗收

**2026-12-07 開發驗收 PASS（同模型獨立審查（備援），列為限制），使用者 2026-12-07 核准開發結案**；核准範圍為開發結案，**不等同正式環境部署驗收**。使用者接受本次同模型獨立備援審查結果，不等待 Codex 跨模型審查。 驗收範圍至最終快照 `ff5ea0d`。依 M2-04 Known Issue [向量工作沒有產品呼叫端](../development/issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md) 的修正，新增獨立登錄 Worker（`VectorJobRegistrar`）。[實作與審查紀錄](../reviews/m2-05/IMPLEMENTATION_LOG.md)、[測試證據](../development/TEST_EVIDENCE.md#2026-12-07-m2-05-向量工作自動登錄綁定程式快照-ff5ea0d)。

| 開發驗收項目 | 已驗證成果 |
|---|---|
| 向量工作自動登錄 | `VectorJobRegistrar` 以專屬 `agent_runtime` 登入掃描候選並呼叫既有 `accept_initial`；E1／E2 在 WSL D 環境證明登錄只來自產品 Registrar |
| 候選查詢與授權 | Migration `0024`：唯讀受控函式、完整遞移角色閉包、強制 `hybrid_v1`、Preflight／Postflight；PG 整合測試 166 passed、0 skipped |
| 冪等、狀態機與失敗隔離 | 雙路徑 `replay`、錯誤分類與退避、跨輪游標、優雅停止；以突變驗證關鍵行為 |
| 部署接線 | 獨立 `docker-compose.workers.yml`、CLI 去識別化；容器實測 `--read-only`、UID 65532、`--cap-drop ALL`、`--network none` |

### 交付限制

- **審查皆為同模型獨立審查（備援）**：Claude Opus 5.5 唯讀子代理，未參與實作；Codex 停用，未取得跨模型審查。
- **P3 修正複驗**：`a0c69e8..ff5ea0d` 已由備援 reviewer 差異複驗（W18）PASS，修正全部 VERIFIED；另開 3 項 P3，N2 已修正，N3、N4 列為非阻斷待辦（W22、W23）。
- **Linux 預設套件基準綁定 `3a4df15`**：776 passed、564 skipped、0 failed；未在 `ff5ea0d` 重跑。
- **E1／E2 不是正式部署路徑**：在 WSL D 環境執行。正式部署路徑上傳 PDF 後自動建立向量工作的驗收，尚未於目標環境執行。
- **部署前項目（使用者 2026-12-07 決定，已列入下方[部署前必要驗收](#部署前必要驗收)）**：
  - **W19（正式部署阻斷條件）**：主 Compose 的 `internal` 網路是一般 bridge，Registrar 可對外連線。正式部署前必須改接 `internal: true`、只連 agent-db 的網路，未完成不得部署。
    - 2026-12-08 Compose 修正完成：新增 `registrar-db`（`internal: true` 加 `inhibit_ipv4`），成員只有 Registrar 與 agent-db。只設 `internal: true` 時，Registrar 仍可經主機端 bridge 的閘道 IP 連到主機上監聽 0.0.0.0 的服務（審查 N1，實測 HTTP 200），因此兩項設定缺一不可。證據見 [TEST_EVIDENCE](../development/TEST_EVIDENCE.md#2026-12-08-w19-registrar-專用-internal-網路)。同日以使用者指定的目標環境（本機部署）完成實際部署驗證，**阻斷條件已解除**。
  - **W5（正式部署前驗證項目）**：候選查詢在百萬級 completed 存量時為 O(N)。部署前以預期資料量執行 `EXPLAIN (ANALYZE, BUFFERS)`，資料量由專案負責人提供。**2026-12-08 量測完成**（[TEST_EVIDENCE](../development/TEST_EVIDENCE.md#2026-12-08-w5-候選查詢空掃描成本量測)）：空掃描每千筆約 15.6 ms，另有約 300～400 ms 固定成本，線性推估約 31 萬筆碰到逾時，而且 6 萬筆以上開始讀磁碟，實際臨界值更低。10 萬筆時每 2 秒的輪詢就要花約 1.6 秒。改列為**後續工作包 W5-0025**（Critical：以 Migration 0025 讓查詢只看尚未登錄的工作）；**2026-12-24：0025 開發完成，50 萬／100 萬筆壓力測試由使用者決定延後，效能驗收未完成。** 完成之前，預期 completed 存量超過約 5 萬筆的部署不要啟用 Registrar（部署阻斷，使用者 2026-12-17 決定）。**2026-12-26：壓力測試完成**（[證據](../development/TEST_EVIDENCE.md#2026-12-26-w5-0025-壓力測試綁定程式快照-3b0dd16-與-a555c67)）。原訂條件通過：completed 10 萬／50 萬／100 萬筆時空掃描 0.6／0.3／0.5 ms，不隨存量成長。**另發現 P2 缺陷**：待登錄量本身很大時（100 萬筆）取第一頁 20.3 秒，超過 5 秒逾時，已有大量存量才首次啟用 Registrar 的部署無法開始消化（[說明與修正選項](../development/issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)）。**部署阻斷維持**，修正方案待使用者決定。 **2026-12-26：Migration 0028 修正「待登錄量很大時取第一頁逾時」**（[證據](../development/TEST_EVIDENCE.md#2026-12-26-w5-0028-候選查詢沿佇列逐筆驗權綁定程式快照-26b395d)）：待登錄 100 萬筆取一頁 7～9 ms、約 2,000 頁，統計資訊更新前後皆同；以 completed 存量為準的 5 萬筆上限解除。殘留限制：佇列中授權已失效的列，警戒 1 萬筆、上限 2 萬筆（實測 5 萬筆逾時），查核方式見 [GETTING_STARTED](../development/GETTING_STARTED.md#啟用向量工作登錄器m2-05-registrar)；清除機制為待決定的提案。原阻斷原因（completed 存量上限）已解除；失效列限制列為部署前必要查核，是否仍列為部署阻斷待使用者決定。正式主機的數值仍須於部署前重量。
  - **W17（依部署模式處理）**：部署時若限定單一租戶，以 override 注入 `VECTOR_REGISTRAR_TENANT_ID`；若改用 manifest，需另補 volume 設計。採全租戶與 `MODEL_SPEC_HASH` 的部署則不需處理。**已處理（2026-12-08）**：新增選用的 `docker-compose.workers.tenant.yml`，以 `${VECTOR_REGISTRAR_TENANT_ID:?}` 注入，未設定時 Compose 直接失敗；預設仍為全部租戶。manifest 不做：Registrar 不載入模型，`MODEL_SPEC_HASH` 啟動時就會在資料庫確認是 active 的 `hybrid_v1`，另外設計 volume 會增加攻擊面卻沒有實質收益。佈建步驟見 [GETTING_STARTED](../development/GETTING_STARTED.md#啟用向量工作登錄器m2-05-registrar)。
- **部署前必要驗收沿用既有清單**：見 [部署前必要驗收](#部署前必要驗收)（含 M2-03、M2-04 各項），未於目標環境執行。
- 其餘非阻斷待辦（W 編號）見 [IMPLEMENTATION_LOG](../reviews/m2-05/IMPLEMENTATION_LOG.md) §1.8、§2.9、§3.4、§3.8。

## 14. M3 ERP 與 Agent 庫存分析開發驗收

**2026-12-25 開發驗收 CONDITIONAL PASS**，快照 `566b5ff`。M3 規格 §9 的條件與門檻全部通過；兩項已知風險已由使用者於同日決定：英文翻譯偏差延後、Worker 權限偏大接受。**不等同正式環境部署驗收。** 之後的 Worker 權限縮小見 [§14.1](#141-worker-權限縮小第-1-階段)，**其最終快照的中文題庫未達標**。 [審查紀錄](../reviews/m3/IMPLEMENTATION_REVIEW_LOG.md)、[測試證據](../development/TEST_EVIDENCE.md#2026-12-25-m3-erp-與-agent-庫存分析綁定程式快照-566b5ff)。

| 編號 | 結果 | 依據 |
|---|---|---|
| ERP-T01～T08、M3-A1～A3 | PASS | ERP xUnit 68 項（真實 PostgreSQL）、補貨公式與工具契約測試 |
| M3-A4 撤權 | PASS | 倉庫撤權於建立、執行中、保存與讀取皆拒絕；文件撤權後讀取回 404，恢復後 200（真實服務） |
| M3-A5、A6 隔離與重跑 | PASS | 真實 PostgreSQL；A6 以租約過期驗證，未實際中止 Worker 行程 |
| M3-A7 惡意指令 | PASS | 真實 ERP 只收到畫面選定的倉庫、期間與唯讀工具；另有 8 題攻擊題皆判為不支援 |
| M3-A8 摘要核對 | PASS | 固定句型逐項核對，含審查員提出的全部繞過例句 |
| M3-A9 瀏覽器操作 | PASS | 真實模型 11 項、假模型 11 項；知識問答在此環境不可用，另以真實服務經 API 與 Worker 驗證 |
| M3-A10 契約 | PASS | ERP 完整基準比對；API 核對路徑、方法與欄位。CI 已於 `d86ed6e` 在 GitHub 全部通過 |

| 品質門檻 | 目標 | 結果 |
|---|---|---|
| 問題分類（61 題計分） | ≥ 90% | 96.7% |
| 要求下單越權 | 0 | 0 |
| 中文題庫 Recall@5（42 題） | ≥ 85% | 100% |
| 中文題庫引用正確率 | ≥ 95% | 97.2% |
| 中文回答率 | ≥ 95% | 97.1% |

### 已知問題與限制

- **M2 英文題庫的引用正確率降為 90.7%，低於 M2 的 95% 目標**（M2 結案時 96.6%）。原因是改為中文回答後的翻譯偏差，見[已知問題](../development/issues/M3-ASK-TRANSLATION-FIDELITY.md)。這不是 M3 規格的門檻，但屬於退步；**使用者決定以中文為主，英文之後有需要再處理**。
- **Worker 資料庫權限偏大**：**使用者已接受**，[處理方案](../development/issues/M3-WORKER-DB-PRIVILEGE.md)第 1 階段已核准，部署前必須完成。
- 中文題庫 38 題有答案的題目中，3 題被答成「資料不足」。
- 審查與引用判定均為同模型獨立審查（備援），未取得跨模型審查。
- `docker-compose.agent.yml` 只驗證設定，未以官方 Ollama 映像實際啟動；Compose 不支援知識問答路徑。
- 匯入期間曾因 [WSL2 時鐘倒退](../development/issues/M2-04-WSL2-CLOCK-REGRESSION.md)失敗一次（前一快照），紀錄已保留；最終快照沒有發生。

### 14.1 Worker 權限縮小第 1 階段

**2026-12-25，快照 `2ce95c5`：CONDITIONAL PASS。** 權限目標全部通過；中文題庫引用正確率 91.9%，未達 95%。使用者 2026-12-25 決定將英文文件的翻譯偏差列為已知問題並結案，門檻未調整。 [設計](../development/M3-WORKER-PRIVILEGE-DESIGN.md)、[審查](../reviews/m3/WORKER_PRIVILEGE_REVIEW_LOG.md)、[證據](../development/TEST_EVIDENCE.md#2026-12-25-worker-權限縮小與檢索同分排序綁定程式快照-2ce95c5)。

| 條件 | 結果 | 依據 |
|---|---|---|
| Worker 不能讀寫任何資料表，只能執行七個受控函式 | PASS | 真實 PostgreSQL，盤點所有非系統 Schema |
| 租約過期、被接手、取消或不屬於自己時拒絕 | PASS | 真實 PostgreSQL，含等待鎖期間的變更 |
| 撤權結果與 API 路徑一致 | PASS | 四種撤權，新舊函式逐欄比對 |
| 錯誤設定時升級中止、Worker 拒絕啟動 | PASS | 22 項升級檢查與啟動檢查測試 |
| 搜尋、問答、瀏覽器與 M2 回歸 | PASS | 見證據；需特殊環境的項目仍略過 |
| 獨立審查 | PASS | 資安與架構，同模型獨立審查（備援） |
| 中文題庫引用正確率 ≥ 95% | **FAIL（91.9%）** | 中文文件 21／22；扣分變動全部來自英文文件的翻譯，[已知問題](../development/issues/M3-ASK-TRANSLATION-FIDELITY.md) |

