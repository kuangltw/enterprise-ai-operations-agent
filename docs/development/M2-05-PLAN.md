# M2-05 規劃：向量工作自動登錄（上傳到可檢索）

- 狀態：**M2-05-0～M2-05-4 全部完成，已實作並測試；使用者 2026-12-07 核准開發結案（不等同正式環境部署驗收）**，見 [ACCEPTANCE §13](../testing/ACCEPTANCE.md#13-m2-05-向量工作自動登錄開發驗收)。原規劃：2026-12-07 由使用者授權規劃並由主管拍板關鍵決策。第 3 輪審查範圍、門檻與輪數上限見[審查歸檔 §7](../reviews/m2-05/DESIGN_REVIEW_LOG.md)。
- 來源：[M2-04 向量工作登錄沒有產品呼叫端](issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md)（部署前阻斷，建議 P2）。
- 設計規格：[M2-05-DESIGN.md](M2-05-DESIGN.md)（設計草案 v3.1，規劃中、尚未實作）。
- 審查歸檔：[M2-05 設計審查與決議歸檔](../reviews/m2-05/DESIGN_REVIEW_LOG.md)（完整記錄第 1 輪與第 2 輪審查結論、缺陷與主管裁決）。
- 範圍外：[Ask 回答語言與中文題目](issues/M2-04-ASK-ANSWER-LANGUAGE.md)（已決不納入 M2-05）、`accept_rebuild`／模型規格切換自動重登（已決不納入 M2-05）、[部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收)（維持在部署階段）。

## 1. 目標

文件上傳並解析完成後，不需人工或測試介入，即可建立向量工作並完成 Build，由 Owner 發布後被 Search／Ask 取得。

## 2. 現況事實（已查證）

- `vector_index.accept_initial(t, source_job, model_hash, request_key)` 已存在（`0018_vector_admission.sql`），只授予 `agent_runtime`，回傳 `grant_id、job_id、outcome(accepted/replay)、job_status`，已具冪等語意（`replay`）；既有 `accept_initial`／`accept_internal`（`0018`/`0021`）未內建 `lock_timeout`／`statement_timeout`，故由呼叫端在 Engine 連線層與每筆短交易開頭顯式設定。
- `apps/api/src` 目前沒有任何程式呼叫它；`vector_index_worker.py` 只負責「領用後」的流程（`claim`、embedding、Qdrant 寫入、`complete_build`）。
- 解析工作由 `document_index_worker.py` 的 `run_job` 執行，它只持有 Broker／Writer 引擎，**不持有** `agent_runtime` 身分。
- 因此 M2-05 的核心是：決定誰用 `agent_runtime` 身分、在何時、以什麼冪等鍵呼叫 `accept_initial`。

## 3. 設計選項

| 選項 | 做法 | 優點 | 風險 |
|---|---|---|---|
| A 解析 Worker 內呼叫 | 解析寫回成功後，同流程呼叫 `accept_initial` | 延遲最低 | Worker 需取得 `agent_runtime` 權限，破壞既有權限隔離（Worker 登入刻意不得持有 `accept_*` 執行權，見 0020 隔離檢查）；呼叫失敗會與解析結果耦合 |
| B 獨立登錄 Worker（建議） | 新增小型 Registrar，以專屬 `agent_runtime` 登入（`agent_vector_registrar`）掃描「解析完成、無向量工作」的版本後登錄 | 既有 Worker 隔離不變；獨立行程、無 HTTP、零外部憑證、專屬登入稽核；失敗與重試獨立；天然冪等補漏 | 多一個部署單元；有掃描延遲；資料庫層同位於多租戶 `agent_runtime` TCB 內（僅呼叫兩支函式為應用層節制） |

**已決定採用選項 B。** 理由：不改動已通過多輪安全審查的 Worker 隔離邊界與既有授權函式契約；登錄失敗不影響解析結果；掃描式可補漏歷史上傳。詳見 [M2-05-DESIGN.md](M2-05-DESIGN.md)。

## 4. 工作包切分

| 工作包 | 內容 | 驗收 |
|---|---|---|
| M2-05-0 前置設計與審查 | 完成選項 B 詳細設計：`request_key` 決定性 UUIDv5 推導、候選查詢受控 SQL 函式（Migration `0024`，含完整遞移角色閉包、`pg_attribute` 動態白名單與 `public.document_upload_retired_keys` View 閉包、硬性 `hybrid_v1` 強制、2×2 無 `OR` 靜態分支與 3 個查詢索引）、SQLAlchemy 2.x 安全 Engine 與雙層交易逾時、獨立設定與 Manifest 安全、單輪 Keyset 單調翻頁防錯峰 HoLB 狀態機、並行安全、獨立 `docker-compose.workers.yml`、TCB 威脅模型與測試矩陣（見 [M2-05-DESIGN.md](M2-05-DESIGN.md) 與 [DESIGN_REVIEW_LOG.md](../reviews/m2-05/DESIGN_REVIEW_LOG.md)） | Architect＋Security Reviewer（Codex sol high 經 `hc` 唯讀；不可用時由 Claude 唯讀備援）第 3 輪差異覆審 PASS（範圍與門檻見審查歸檔 §7，最多 2 輪） |
| M2-05-1 Migration 與登錄核心 | 新增 `0024_vector_initial_candidates`（唯讀受控函式 `vector_index.list_initial_candidates`＋3 個查詢索引＋完整 Preflight/Postflight）與 `apps/api/src/vector_job_registrar.py` 核心（嚴禁匯入 `src.settings`/`src.db`、獨立環境與 Manifest 安全載入、SQLAlchemy 2.x 安全 Engine 與每筆 `SET LOCAL` 逾時、`verify_ready` 連線期實證、基礎 `run_once`）；不直接寫表 | 單元測試（U1、U2、U5 環境與 Manifest）＋真實 PostgreSQL 整合測試（P1、P2 基礎、P3），0 skipped |
| M2-05-2 冪等、狀態機、失敗與隔離測試 | 補齊完整錯誤分類／退避／冷卻（含 `42501`/`22023`/`55000`/`55P03` 與非 `55P03` 不歸零之連續 3 筆 `55P03` 提早退避）／單輪 Keyset 單調翻頁（防錯峰冷卻 HoLB）／優雅停止狀態機與完整 PG 整合測試：雙路徑 `replay`、無 grant 孤兒列、active `dense_v1` 拒絕、完整遞移角色閉包（含 `document_upload_retired_keys` 與 `document_versions` 動態白名單）、跨租戶隔離、2 秒內 `55P03` 與錯峰冷卻無 HoLB、雙 Registrar 真實並行 | 測試 U3、U4、P2（完整）、P4、P5、P6、P7、P8 全過，0 skipped |
| M2-05-3 部署接線與全鏈驗證 | CLI 入口（最外層去識別化例外防護）、**獨立 `docker-compose.workers.yml`（不動主 `docker-compose.yml`；保留 `${VECTOR_REGISTRAR_DATABASE_URL:?...}` Fail-Closed、`profiles: ["workers"]`、零 `ports`、`user: "65532:65532"`、`build: { context: ./apps/api }`、`PYTHONDONTWRITEBYTECODE: "1"`、僅注 `VECTOR_REGISTRAR_*`）**與 `.env.example` 留空鍵；新增**獨立全鏈測試檔**（不修改 `apps/api/tests/m2_04_d_pipeline.py`）以真實 PDF 走完「上傳→解析→登錄→Build→Owner 發布→Search／Ask」，不由測試代為登錄 | U5（CLI、預設 `docker compose config --quiet` 與 `-f docker-compose.yml -f docker-compose.workers.yml --profile workers config`）、E1、E2 全鏈測試通過；既有 M2-04-D 回歸不退化；最終 Diff 雙角色審查 PASS |
| M2-05-4 文件與結案 | 更新 CURRENT_STATE、PROGRESS、TEST_EVIDENCE、ACCEPTANCE；關閉 Known Issue | 使用者核准結案 |

## 5. 風險評分（初評，實作後依 Git Diff 重評）

- **命中強制條件：** Idempotency（冪等性）、Recovery（失敗重試）、背景任務重試、Tenant Isolation／授權（以 `agent_runtime` 呼叫授權函式）、Migration（新增 `0024`）。
- 結論：**升級**。需 `architect`＋`security-reviewer` 先審設計再實作（Codex：`gpt-6.1-sol / high`；AGY：`pro`），皆須唯讀並以 `hc` 核對模型與唯讀證據。
- 是否新增 Migration：**需要**（`0024_vector_initial_candidates`）。實證：`agent_runtime` 對 `public.document_index_jobs`、`index_auth_grant.accepted` 與 `vector_index.*` 均為零權限且既有 `accept_internal`／`assert_runtime_caller` 執行期強制檢查該零權限閉包，故不可直接開放表或檢視，須以 `SECURITY DEFINER` 唯讀函式 `vector_index.list_initial_candidates` 提供最小候選識別（並維持不改 `vector_index.scope()` 作為已審可接受取捨，由 `0024` Postflight 與 P2 補強）；加分項 +2，已納入前置與實作後雙角色審查（詳見 [M2-05-DESIGN.md §2 與 §10](M2-05-DESIGN.md)）。

## 6. 已決事項（2026-12-07 拍板定案）

1. **架構方案（已決：選項 B）**：採用獨立登錄 Worker（`VectorJobRegistrar`），以專屬 `agent_runtime` 登入（`agent_vector_registrar`，`WITH INHERIT TRUE, SET FALSE, ADMIN FALSE`）掃描「解析完成、無向量工作」版本後呼叫既有 `vector_index.accept_initial`，不得改動既有 Worker 隔離邊界與既有授權函式契約。
2. **候選查詢與 Migration（已決：新增 `0024_vector_initial_candidates` 受控 SQL 函式與 3 個查詢索引）**：經查證 `0012`–`0023` 權限矩陣與 `accept_internal`／`assert_runtime_caller` 閉包檢查，`agent_runtime` 不可直接讀取 `public.document_index_jobs`、`index_auth_grant.accepted` 或 `vector_index.*`，故新增唯讀 `SECURITY DEFINER` 函式 `vector_index.list_initial_candidates`（`OWNER TO agent_vector_owner`，僅授 `agent_runtime`，內建完整遞移角色閉包、硬性 `hybrid_v1` 強制與 Keyset 游標，不改動既有表結構與既有函式，詳見 [M2-05-DESIGN.md §2](M2-05-DESIGN.md)）。
3. **模型規格切換與 `accept_rebuild`（已決：不納入 M2-05）**：模型規格切換時不自動以新 `model_hash` 重登已有向量工作的舊版本；`accept_rebuild` 維持不納入 M2-05。
4. **Ask 回答語言問題（已決：不納入 M2-05）**：維持排除於 M2-05 範圍外，留待後續另行排程。
5. **部署前必要驗收（已決：維持在部署階段）**：Qdrant Token Broker 三帳號隔離、uvicorn＋Nginx、`systemd --system` Parser 與 Ollama 部署項目均維持留在部署階段，不納入 M2-05。
6. **Compose 與 CI 隔離（已決：不動主 `docker-compose.yml`，新增獨立 `docker-compose.workers.yml`）**：因 Docker Compose 變數插值早於 `profiles` 過濾，將 `vector-registrar` 移至獨立 override 檔 `docker-compose.workers.yml`（保留 `${VECTOR_REGISTRAR_DATABASE_URL:?...}` Fail-Closed、`profiles: ["workers"]`、`user: "65532:65532"`、`build: { context: ./apps/api }`、`PYTHONDONTWRITEBYTECODE: "1"`、零 `ports`、僅注 `VECTOR_REGISTRAR_*`），確保 M1 CI 的預設 `docker compose config --quiet` 與 `.env.example` 留空鍵零衝突。

## 7. 不做的事

- 不改 Worker 隔離邊界與授權函式契約（含維持不修改 `accept_initial`/`accept_internal`/`scope`）。
- 不修改主 `docker-compose.yml`（改以獨立 `docker-compose.workers.yml` 接線）。
- 不修改既有 `apps/api/tests/m2_04_d_pipeline.py`。
- 不自動推送、合併或部署。
- 不實作 M3。
