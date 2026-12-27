# Enterprise AI Operations Agent（企業 AI 營運代理系統）

> **目前階段（2026-12-25）：M3 ERP 查詢、Agent 與庫存分析開發驗收 CONDITIONAL PASS，已合併至 `main`；背景程式的資料庫權限已縮小（第 1 階段 CONDITIONAL PASS）。** 最新版本的中文題庫引用正確率為 91.9%，未達 95% 目標；扣分的變動來自英文文件以中文回答時的[翻譯偏差](docs/development/issues/M3-ASK-TRANSLATION-FIDELITY.md)。M2 已完成開發驗收；W5-0025 大量資料壓力測試已於 2026-12-26 完成，平常運作的成本不再隨存量成長，但發現[待登錄量很大時會逾時](docs/development/issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)，資料量上限的部署限制維持。正式部署前必要驗收尚未執行。 [當前交接](docs/development/CURRENT_STATE.md) · [驗收紀錄](docs/testing/ACCEPTANCE.md)

本專案是可公開檢視的企業 AI Agent + RAG（檢索增強生成）參考實作，包含 **SOP 知識問答、庫存與銷售分析、採購建議及人工核准、Agent 執行監控**。重點為跨系統整合、權限、安全交易與可復原性。

## MVP（最小可行產品）

| 模組 | 規劃功能 | 狀態 |
|---|---|---|
| SOP 知識問答 | 文件上傳、Hybrid Retrieval（混合檢索）、引用來源、ACL（存取控制清單） | **開發驗收完成。** 上傳、授權、隔離解析、切分、自動登錄向量工作、向量索引、Hybrid 檢索、本機問答與來源引用已有開發驗收證據；目標環境部署前驗收待執行。 |
| 庫存與銷售分析 | 呼叫受控 ERP API、確定性庫存與銷售計算 | **開發驗收 CONDITIONAL PASS。** 以中文詢問庫存、銷售、未到貨採購與補貨建議；數字由程式計算，AI 只負責分類與摘要，唯讀、不下單。 |
| 採購與人工核准 | 建議草稿、審核、重新驗證、冪等 ERP 寫入 | 規劃中 |
| Agent 執行監控 | Run 歷程、Trace（追蹤）、延遲、Token 與成本 | 規劃中 |

## 實作進度與下一里程碑（2026-12-25）

> 本表區分「功能已實作」與「正式環境已驗收」。已完成核心不代表全部部署或產品驗收通過。

| 階段 | 實際進度 | 尚缺事項 |
|---|---|---|
| **M1：基礎平台** | React／FastAPI／Demo ERP 基礎、登入、JWT、Tenant、ACL 與 CI 已有實作；**有條件驗收** | 歷史登出 500 追蹤與正式環境驗證 |
| **M2-01：文件上傳** | PDF 上傳至 MinIO、文件版本、ACL、Idempotency（冪等性）、Storage Key Registry（儲存鍵登錄）、持久化 Upload Attempt（上傳嘗試）、同版本安全換鍵與索引工作登錄已實作 | 正式部署角色／憑證切換及故障還原驗證；Cleaner DELETE 尚未放行 |
| **M2-02：索引 Worker 與 PDF 解析／Chunking** | **獨立最終覆核與本機隔離驗收完成，PR #2 已合併**。單租戶 Worker 領用、systemd Parser 隔離、硬截止與回收、具頁碼與版本的區塊寫回 | 驗證目標部署環境 |
| **M2-03：Embedding 與向量索引** | **開發驗收 PASS**。固定版本 BGE-M3、Qdrant 寫入、對帳與重建已驗證。[開發驗收](docs/testing/ACCEPTANCE.md#11-m2-03-embedding-與向量索引開發驗收) | 目標環境部署前必要驗收 |
| **M2-04：SOP 檢索與問答** | **已結案，PR #4 已合併**。A 新版上傳、B Hybrid 檢索（Qdrant RRF＋PostgreSQL 權威核對）PASS；C 知識問答 Ask、本機 Ollama 與引用 PASS；D 全鏈整合、品質資料集與效能 CONDITIONAL PASS（P3 接受風險）。[驗收矩陣](docs/development/M2-04-ACCEPTANCE.md) · [D 替代驗收](docs/development/M2-04-D-ALTERNATIVE-ACCEPTANCE.md) | 目標環境部署前必要驗收（Broker 帳號隔離、Ollama 設定等）；[回答語言](docs/development/issues/M2-04-ASK-ANSWER-LANGUAGE.md)已由 M3 解決，但產生[翻譯偏差](docs/development/issues/M3-ASK-TRANSLATION-FIDELITY.md)；向量工作產品呼叫端已由 M2-05 解決 |
| **M2-05：向量工作自動登錄** | **開發驗收 PASS，[PR #5](https://github.com/kuangltw/enterprise-ai-operations-agent/pull/5) 已合併**。獨立 Registrar、受限角色、冪等登錄、唯讀候選查詢、錯誤退避與租戶限定；已驗證產品路徑自動登錄及跨租戶隔離。[設計](docs/development/M2-05-DESIGN.md) · [實作紀錄](docs/reviews/m2-05/IMPLEMENTATION_LOG.md) | 專用網路隔離（W19）已完成並經本機部署驗證、候選查詢效能（W5-0025、W5-0028：待登錄 100 萬筆取一頁 7～9 ms，開發機量測；失效列清除列為[待辦](docs/development/CURRENT_STATE.md#待辦清單2026-12-27)）、單一租戶 override 與佈建指引（W17）已完成 |
| **M3：ERP 查詢、Agent 與庫存分析** | **開發驗收 CONDITIONAL PASS**。Demo ERP 唯讀端點與短效服務權杖、確定性補貨計算、背景執行佇列、LangGraph 流程、營運助理畫面；分類 96.7%、中文題庫引用 97.2%（權限縮小後的最新版本為 91.9%，未達標）、下單越權 0。[規格](docs/development/M3-DESIGN.md) · [驗收](docs/testing/ACCEPTANCE.md#14-m3-erp-與-agent-庫存分析開發驗收) | 英文文件翻譯偏差（M2 英文題庫引用 89.2%，目標 95%）、[Worker 權限縮小](docs/development/issues/M3-WORKER-DB-PRIVILEGE.md)（第 1 階段已完成；部署前須在目標環境確認）、目標環境部署驗收 |
| **M4～M6：採購核准、監控與公開 Demo** | **尚未開始** | 端到端業務整合、治理及產品驗收 |

隔離環境已驗證授權上傳、Worker 領用、PDF 解析、區塊寫回、向量索引的寫入、對帳與重建，以及版本發布、ACL 檢索、本機 LLM 回答與來源引用；M2-04-D 以 129 題品質資料集完成全鏈評估（Recall@5 1.0、引用正確率 96.6%、拒答 12/12；改為一律中文回答後重跑，引用為 89.2%～90.7%）。正式環境部署前驗收尚未執行。

### M2-05 驗收證據

- 最終程式快照 `ff5ea0d`：Linux 單元 193 passed、PostgreSQL seed 1 passed、整合 166 passed，均無跳過；Windows 單元與 CLI 212 passed、2 skipped；WSL 真實全鏈與回歸 8 passed。
- Linux 預設套件快照 `3a4df15`：776 passed、564 skipped、0 failed（未於 `ff5ea0d` 重跑）。
- 架構與資安最終審查 PASS，P0～P2 = 0；同模型獨立備援審查，未執行跨模型審查。
- 已關閉 [向量工作缺乏產品呼叫端](docs/development/issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md)。正式部署仍須完成必要驗收。

完整證據：[驗收紀錄](docs/testing/ACCEPTANCE.md) · [測試證據](docs/development/TEST_EVIDENCE.md) · [PR #5](https://github.com/kuangltw/enterprise-ai-operations-agent/pull/5)。

### W5-0025 驗證證據（候選查詢效能修正）

- 程式快照 `4699a6a`：PostgreSQL 隔離整合 181 passed、1 skipped（壓力測試）；全部測試（CI 設定）803 passed、564 skipped、0 failed，略過者需要專用隔離環境。
- 架構與資安審查 P0～P2 = 0；同模型獨立備援審查，未執行跨模型審查。50 萬／100 萬筆壓力測試**尚未執行**。
- [設計](docs/development/W5-0025-DESIGN.md) · [測試證據](docs/development/TEST_EVIDENCE.md)

### 歷史驗證證據

**M2-01：** [M2-01 上傳恢復 Commit](https://github.com/kuangltw/enterprise-ai-operations-agent/commit/7087240a510d3bea0b68159ce41fcf2971af832d)；隔離 Key Registry／上傳恢復專項測試 **51 passed**、Playwright 回歸 **5 passed**（見[開發進度](docs/development/PROGRESS.md)）。該 Commit 的 [M1 CI](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43690901479)、[Key Registry CI](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43690901490) 與 [Gitleaks](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43690901536) 均已通過。獨立安全審查結論仍為 **CONDITIONAL PASS（有條件通過）**。

M2-02 最終覆核的完整 systemd 隔離 E2E **19 項通過**，其中管理查核失聯與 Broker 逾期主動終止也先單獨驗證。0016 租約取消專項 **29 項通過**，Linux 核心期限測試 **3 項通過**。[M2-02 驗收紀錄](docs/testing/ACCEPTANCE.md#10-m2-02-索引-worker-與-pdf-解析驗收2026-11-29)

**安全限制：** Cleaner DELETE（正式物件刪除）未實作且禁止啟用；`waiting_fence` 表示尚待證明舊 PUT 已排空，**不代表刪除授權**。正式部署還須驗證角色拆權、租戶儲存隔離、舊 Worker／憑證清退、備份還原及故障切換。相關設計見 [換鍵 ADR](docs/architecture/ADR-M2-01-KEY-ROTATION.md)及[清理安全設計](docs/architecture/M2-01-CLEANUP-DESIGN.md)。

## 預定架構

```mermaid
flowchart TD
  UI["React + TypeScript（前端）"] --> API["Python / FastAPI（身分驗證與 API）"]
  API --> AG["LangGraph（Agent 編排）"]
  AG --> RAG["RAG（知識檢索）"]
  AG --> TOOLS["Tool Registry（工具註冊與授權）"]
  AG --> APR["Approval（核准流程）"]
  TOOLS --> ERP["C# / ASP.NET Core（Demo ERP）"]
  RAG --> Q["Qdrant（向量索引）"]
  APR --> DB["PostgreSQL（業務狀態）"]
  API --> DB
  ERP --> EDB["PostgreSQL（獨立 ERP 資料庫）"]
  WORK["Worker（背景工作程序，由 PostgreSQL 領取工作）"] --> DB
  WORK --> ERP
```

- 採用 Modular Monolith（模組化單體）+ Worker（背景工作程序），暫不導入 Microservices（微服務）。
- AI 核心：Python、FastAPI、LangGraph、Qdrant、Redis、MinIO。
- **Demo ERP：C# + ASP.NET Core Web API**，透過 OpenAPI（開放 API 規格）與 AI 核心整合；使用獨立 PostgreSQL Schema／資料庫帳號，首選獨立資料庫。
- LLM（大型語言模型）負責語意理解與說明；庫存計算、授權、審核及交易寫入由確定性程式負責。
- PostgreSQL 為業務資料的 Source of Truth（權威資料來源）；Qdrant 是可重建的檢索索引。

## 已實作 RAG 文件處理流程

```mermaid
flowchart LR
  UP["文件上傳與版本管理"] --> PAR["隔離 PDF 解析與切分"]
  PAR --> REG["VectorJobRegistrar（自動登錄）"]
  REG --> IDX["Embedding 與向量索引 Worker"]
  IDX --> QD["Qdrant"]
  QD --> SEARCH["Hybrid Retrieval（混合檢索）"]
  PG["PostgreSQL：版本與 ACL"] --> SEARCH
  SEARCH --> ASK["Ollama 問答與來源引用"]
```

此流程已於隔離環境取得端對端驗證證據；正式部署仍須完成網路、帳號與效能驗收。

## 技術文件

| 文件 | 內容 |
|---|---|
| [系統架構](docs/architecture/SYSTEM.md) | 模組職責、資料流與可靠性 |
| [資料庫 Schema（結構）](docs/database/SCHEMA.md) | PostgreSQL DDL（資料定義語言）與資料約束 |
| [API Contract（介面契約）](docs/api/CONTRACT.md) | REST、SSE、ERP Tool 規範 |
| [Agent Workflow（代理程式工作流程）](docs/agent/WORKFLOW.md) | State、Node、核准及恢復 |
| [驗收測試](docs/testing/ACCEPTANCE.md) | 測試案例、量測門檻與發布條件 |
| [安全設計](docs/security/SECURITY.md) | 租戶隔離、工具授權、資料保護 |
| [ADR（架構決策紀錄）](docs/adr/README.md) | 設計取捨及替代方案 |
| [AGENTS.md](AGENTS.md) | AI Coding（AI 輔助程式開發）及文件規範 |
| [Codex 自主開發循環](docs/development/AUTONOMOUS_LOOP.md) | 自主開發、額度停止門檻、本機 Hook 與資訊安全 |
| [開發進度](docs/development/PROGRESS.md) | M1～M3 實測紀錄、風險與任務交接 |

## 預定開發順序

1. **M1**：基礎環境、身分驗證、Tenant（租戶）隔離、資料庫 Migration（結構遷移）。
2. **M2**：文件匯入、RAG、來源引用、檢索評估。
3. **M3**：C# Demo ERP、工具契約、Agent 與庫存分析。
4. **M4**：採購草稿、人工核准、Transactional Outbox（交易式寄件匣）與 Idempotency（冪等性）。
5. **M5**：監控、安全與故障恢復測試。
6. **M6**：公開 Demo、文件與 Release（發布）。

## M1 基礎骨架與驗收歷程

已加入 React + TypeScript 前端、FastAPI 健康檢查、ASP.NET Core Demo ERP 健康檢查、兩套 PostgreSQL 資料庫、Alembic / EF Core 初始 Migration、Docker Compose 與 CI 建置設定。

2026-11-12 的 M1-01 本機驗證已通過 Compose 設定、映像建置、Python 測試、C# 與 React 建置、Alembic／EF Core 初始 Migration，以及兩個 API 的 HTTP 健康檢查。指令、結果及未驗證範圍見 [M1 開發環境指南](docs/development/GETTING_STARTED.md)與 [M1-01 驗證紀錄](docs/development/M1-01-VERIFICATION.md)。此段為 M1-01 當時的歷史驗證紀錄；其後身分驗證與租戶隔離核心已另行實作，M1 已有條件驗收，請以[開發進度](docs/development/PROGRESS.md)為準。

## Git 機密防護（本機必須另行啟用）

已新增 `.githooks/pre-commit` 與 Gitleaks（機密掃描）CI。**Git Hook 不會在 Clone 時自動啟用**；請先依照 [自主開發循環文件](docs/development/AUTONOMOUS_LOOP.md) 安裝 Gitleaks 並執行：

```powershell
git config --local core.hooksPath .githooks
python scripts/security/check_staged_secrets.py
```

掃描只是防線之一，任何真實金鑰都不可加入 Git 暫存區，更不可推送到遠端。

## 專案狀態與使用限制

- 依[本機啟動步驟](docs/development/GETTING_STARTED.md#啟動)布建獨立 API 資料庫登入後，可用 `docker compose up -d` 啟動基礎環境。M1 已[有條件驗收通過](docs/testing/ACCEPTANCE.md)，歷史單次登出 500 仍在追蹤。
- 未完成安全、交易一致性及 E2E（端對端）測試前，不可接入真實採購交易。
- 所有展示資料必須為 Synthetic Data（合成資料），禁止提交真實企業資料、個資與密鑰。
- 本專案採用 Apache License 2.0（Apache 2.0 開源授權），詳見 [LICENSE](LICENSE)；第三方套件與整合服務仍須依各自授權條款評估。
- 測試門檻為**預設驗收目標**，並非已取得的測試結果。

### 已知限制：資料量上限（部署阻斷）

- **2026-12-26 更新：以「已完成的索引工作約 5 萬筆」為上限的限制，已由 Migration 0025 與 0028 解除**（開發機量測；正式主機仍須依部署前必要驗收重量）。[量測紀錄](docs/development/TEST_EVIDENCE.md#2026-12-26-w5-0028-候選查詢沿佇列逐筆驗權綁定程式快照-26b395d)
  - 歷史存量 100 萬筆時，每次輪詢的掃描約 0.7 ms；待登錄 100 萬筆時取一頁約 7～9 ms，都不隨資料量成長。
  - 沿革：0024 每次輪詢都掃描全部已完成的工作（10 萬筆約 1.6 秒，推估約 31 萬筆逾時）；0025 改為只看待登錄佇列；0028 改為沿佇列逐筆驗權、取滿即停，解決待登錄量很大時取第一頁逾時（原 20.3 秒）。
- **部署阻斷的狀態**：原阻斷原因（completed 存量上限）已解除；失效列限制列為部署前必要查核，是否仍列為部署阻斷待使用者決定。
- **新的限制：佇列中「授權已失效」的待登錄列數，警戒 1 萬筆、上限 2 萬筆。** 成員、使用者、租戶、文件或文件存取清單任一筆資料被更新時（例如變更成員角色——改成相同角色也算、移除或停用成員、發布同一文件的其他版本），相關的已上傳未登錄工作就會失效並留在佇列，Registrar 每次輪詢都要走過它們（每列約 0.1 ms；實測 5 萬筆時超過 5 秒逾時，登錄會停止）。目前沒有自動清除機制（提案待決定），啟用前後須依[部署說明](docs/development/GETTING_STARTED.md#啟用向量工作登錄器m2-05-registrar)查核。[說明](docs/development/issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)

**設計基準 v0.1，實作進度更新於 2026-12-25。** 實作時若改變設計，必須同步更新文件、測試與 ADR。
