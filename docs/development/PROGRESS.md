# 開發進度（Codex 交接紀錄）

## 2026-12-26 W5-0028 候選查詢沿佇列逐筆驗權（分支 `dev/w5-0028-queue-scan`）

- **緣由**：W5-0025 壓力測試發現待登錄量很大時取第一頁逾時（P2）。使用者 2026-12-26 核准選項 A（新增 Migration 改寫候選查詢）。
- **風險分流**：命中強制條件（授權查詢、SECURITY DEFINER、高風險 Migration）。architect 與 security-reviewer 各做設計審查與實作審查；Codex 沒有可用終端，由 Claude 唯讀備援子代理執行，標示為同模型獨立審查（備援）。
- **做法**：Migration `0028_vector_candidate_queue_scan` 只替換函式本體（`CREATE OR REPLACE`，不取表鎖、不動資料）。以四個靜態游標沿佇列索引走訪，每列用與 0025 逐字相同的授權條件檢查，取滿 `p_limit` 即停。不設掃描列數上限。
- **流程**：設計 v1 → 設計審查（P2 4 項、P3 10 項，全部納入 v2）→ 先寫失敗的測試（在 0027 上 4 項失敗）→ 實作 → 回歸通過 → 實作審查（P2 1 項、P3 6 項，全部處置）→ 百萬筆量測 → 文件同步 → 第 2 輪複驗（第 1 輪項目全部 VERIFIED；新增 P3 10 項，全部處置）→ 以最終快照重跑回歸。
- **結果**：待登錄 100 萬筆取一頁 7～9 ms、約 2,000 頁（修正前 20.3 秒、約 2,804 萬頁）；空掃描 0.7～1.0 ms；統計資訊更新前後一致。[證據](TEST_EVIDENCE.md#2026-12-26-w5-0028-候選查詢沿佇列逐筆驗權綁定程式快照-26b395d)
- **驗收結論：CONDITIONAL PASS。** 設計的驗收 1～4 全部通過，沒有未關閉的 P0～P2。條件有三項：
  1. 審查為同模型獨立審查（備援）；第 2 輪 P3 的處置（只涉及測試與文件）沒有再送複驗。
  2. 數值來自開發機；正式主機須於部署前重量（既有的部署前必要驗收）。
  3. 殘留限制「授權已失效的佇列列」以部署限制處理（警戒 1 萬筆、上限 2 萬筆），沒有清除機制。
- **後續提案**（未實作；使用者 2026-12-27 指示列入待辦，見[待辦清單](CURRENT_STATE.md#待辦清單2026-12-27)）：

  | 提案 | 為什麼 | 不決定的話 |
  |---|---|---|
  | 清除永久失效的佇列列（W5-0025 設計提案 P1） | 失效列只增不減，累積到約 4.5 萬筆登錄會停止；租戶管理員改成員角色就會產生 | 依 GETTING_STARTED 的查核 SQL 每週查，超過警戒值時調高輪詢間隔或改用限定租戶的 Registrar |
  | Registrar 記錄每次掃描耗時或走訪列數並告警 | 目前只能從逾時日誌事後得知 | 以日誌的 `sqlstate=57014` 與查核 SQL 代替 |
  | 候選查詢的禁止角色清單納入 0026 的兩個新角色 | 清單沿用 0025；新角色對受保護物件沒有權限，目前不構成風險 | 下次改寫此函式時一併評估 |
  | 兩項受測試環境時鐘倒退影響的既有測試改為不依賴系統時鐘 | 2026-12-26 回歸各偶發失敗一次，已確認是時鐘倒退 | 失敗時重跑並封存失敗紀錄 |
- **另需使用者決定**：失效列限制是否仍列為「部署阻斷」（原阻斷原因 completed 存量上限已解除）。決定前列為部署前必要查核。
- **狀態**：2026-12-26 快轉合併進 `main`，使用者同日核准推送到 `origin/main`。未部署。

## 2026-12-26 W5-0025 壓力測試（分支 `dev/w5-0025-stress`）

- **範圍與風險**：只改量測測試、隔離測試腳本與文件，沒有產品程式或 Migration 變更；強制條件未命中，加分 0。量測腳本差異另做唯讀審查（同模型獨立審查，備援）。
- **結果**：原訂驗收條件通過（completed 10 萬／50 萬／100 萬筆，空掃描 0.6／0.3／0.5 ms；待登錄 1,000 筆 6.0／6.7／8.5 ms）。百萬筆回填 Migration 5.0 秒；固定成本約 220～280 ms。[證據](TEST_EVIDENCE.md#2026-12-26-w5-0025-壓力測試綁定程式快照-3b0dd16-與-a555c67)
- **新缺陷（P2，OPEN）**：待登錄 100 萬筆時取第一頁 20.3 秒，超過逾時；統計過時時 2 萬筆也曾間歇逾時。部署限制維持。[說明、修正選項與下一步](issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)；設計文件提案 P10。
- **量測測試的調整**：改以讀取頁數與執行時間判定成本（處理設計審查的 N1、N2 兩項 P3）；新增回填與少量待登錄量測；隔離腳本可分別量 0025 升級耗時。審查紀錄檔未更動，N1、N2 的狀態待下次審查時依規則登記。
- **附帶發現**：Migration 0025 的 `NOWAIT` 鎖會撞上 autovacuum，重試即可；已寫入 [GETTING_STARTED](GETTING_STARTED.md#啟用向量工作登錄器m2-05-registrar)。
- **待使用者決定**：是否以新 Migration 改寫候選查詢（高風險，需先做設計審查）；是否調整輪詢頻率。未決定前不修改。
- **未執行**：冷快取、多租戶分布、待登錄量臨界值、推送與合併。

## 2026-12-25 Worker 權限縮小第 1 階段（分支 `dev/m3-worker-privilege`）

- **完成**：Migration 0027；Worker 只屬於 `agent_run_worker`，以執行租約查詢文件；啟動與升級都檢查多餘權限。使用者另核准檢索同分時固定順序。
- **審查**：設計 2 輪、實作 4 輪，最終資安與架構皆 PASS（同模型獨立審查，備援）。[紀錄](../reviews/m3/WORKER_PRIVILEGE_REVIEW_LOG.md)
- **驗收**：快照 `2ce95c5` 的功能、權限與回歸全部通過；**中文題庫引用 91.9%，未達 95%**；使用者決定列為已知問題，以 CONDITIONAL PASS 結案。[證據](TEST_EVIDENCE.md)
- **使用者決定**：剩餘風險只接受於本機開發階段，正式部署前重新評估。第 2 階段（ERP 簽章移出 Worker）未核准。
- **待辦（未執行）**：`test_index_auth_grant_postgres.py` 兩處測試資料可能因 WSL2 時鐘倒退偶發失敗；啟動檢查可再涵蓋 `public` 的 `CREATE` 與同名多載函式。

## 2026-12-25 M3 ERP 與 Agent 庫存分析開發驗收（分支 `dev/m3`）

- **結論：CONDITIONAL PASS**，程式快照 `566b5ff`。規格 §9 全部通過，[驗收](../testing/ACCEPTANCE.md#14-m3-erp-與-agent-庫存分析開發驗收)、[證據](TEST_EVIDENCE.md#2026-12-25-m3-erp-與-agent-庫存分析綁定程式快照-566b5ff)、[審查](../reviews/m3/IMPLEMENTATION_REVIEW_LOG.md)。
- **完成內容**：Demo ERP 四個唯讀端點與服務權杖、確定性補貨計算、Migration 0026 執行佇列、LangGraph 流程與 Agent Worker、Agent API、營運助理畫面、中文題庫與評估腳本。
- **使用者決定（2026-12-25）**：以中文為主，英文來源[翻譯偏差](issues/M3-ASK-TRANSLATION-FIDELITY.md)延後；接受 Worker 資料庫權限偏大，[處理方案](issues/M3-WORKER-DB-PRIVILEGE.md)待核准。是否合併並推送尚待決定。
- **待辦（P3）**：重答規則對簡體來源與範例字串的兩項限制；審查提出的強化建議。皆列於審查紀錄。

## 2026-12-03 M2-04-B Codex 獨立驗收與 AGY 修正交接

- 候選 `39837171554fc909a7f009982eb69589b64e8d0b`、基線 `93384aa2d21790a3f7000f6f0ea04effdb83c860`：**Request Changes**。安全覆核確認 P2：API 持有 Qdrant 管理簽章主密鑰；B2／B3 原定整合驗收案例未齊；B4 初始驗權 DB 故障的 503 契約待實測。[完整發現與 AGY 交接](M2-04-B-CODEX-REVIEW-HANDOFF.md)。
- Codex 獨立回歸 **84 passed、17 subtests passed**；本輪未重跑真實服務整合或模型對照。架構與安全角色依唯讀角色指令完成差異審查；實際模型及工具層級唯讀證據未核對，不以此宣稱完成符合政策的最終複驗。
- 本輪交接文件風險評估：僅記錄審查結果，不改產品、安全契約或 Migration；強制條件未命中，三個加分項各 0，合計 0。主代理檢查文件差異；未執行產品測試、未推送、合併或部署。


## 2026-12-03 M2-04-B 實作與獨立覆核（dev/m2-04）

- **風險初評與重評**：命中強制升級條件（Tenant／RBAC／ACL、PostgreSQL／Qdrant 跨系統一致性與 Migration `0023_m2_04_hybrid_and_search`、並行／冪等／對帳復原）及加分項（修改 Migration `+2`、影響 ≥3 模組與重要 API Contract `+2`，合計 `4`）。實作前由 AGY 唯讀 `pro` `architect`（`10b5a52d-8341-4292-8ad1-16480375c2fd`）與 `security-reviewer`（`2712055d-5594-4b60-bc03-fed279b783f6`）完成前置設計審查（均 `CONDITIONAL PASS`）再動工。
- **B1 模型能力與官方數值對照**：
  - 確認固定 `BAAI/bge-m3`（`revision=5617a9f61b028005a4858fdac845db406aefb181`）ONNX 單次推論輸出 `token_embeddings` `[batch, seq_len, 1024]` 與 `sentence_embedding` `[batch, 1024]`；透過自官方 `sparse_linear.pt` 匯出之 `sparse_linear.npz`（`vocab_size=250002`、SHA-256 `f063b3738963fbba2ca762f9f4d8b3180a75854942c553720a33947315aea3d1`）於本機測試模型目錄 `/tmp/eaia-models/bge-m3-hybrid-5617a9f6` 計算 `hybrid_v1` Sparse 權重。
  - 以獨立 `/tmp/eaia-flagembedding-venv`（`FlagEmbedding==1.4.2`, `torch==2.6.0+cpu`）執行 `scripts/testing/verify_bge_m3_numerical_parity.py`：Dense 6/6 全數通過（`cosine >= 0.99999995`、`l2_diff <= 1.79e-6`），Hybrid Sparse 6/6 全數通過（`keys_match=True`、`max_abs_diff <= 3.576e-7`）。
- **實作範圍**：
  - **向前 Migration（[0023_m2_04_hybrid_and_search.py](../../apps/api/migrations/versions/0023_m2_04_hybrid_and_search.py) / [.sql](../../apps/api/migrations/versions/0023_m2_04_hybrid_and_search.sql)）**：禁用 `offline_mode` 與 `downgrade`；擴充 `model_registry`／`manifests` `profile_version` 與 `vocab_size`、註冊 `hybrid_v1` BGE-M3；擴充 `manifest_chunks` `sparse_indices`／`sparse_values_f32` 與 `enforce_manifest_chunk_profile_row` 觸發器；為 `document_publication.hybrid_build_evidence` 建立 `fk_hbe_manifest_profile`／`fk_hbe_model_profile` 並僅授予 `agent_vector_owner` `SELECT, INSERT`；更新 `scope`、`worker_runtime_binding`、`record_manifest_with_chunks`（保留活躍 `stage_permits` 阻擋與 `sp.job_id = work.id` 綁定）、`load_manifest_for_reconcile`、`complete_build`、`reconcile_build`；冪等重套修正後之 `list_authorized_publications` 與 `verify_query_chunks`（涵蓋舊版 `0022` 存量保全升級）並執行完整 Postflight 權限閉包驗證。
  - **單一 Hybrid Build 與 Qdrant 讀回對帳**：[embedding_provider.py](../../apps/api/src/embedding_provider.py)、[vector_manifest.py](../../apps/api/src/vector_manifest.py)、[vector_embedding_runner.py](../../apps/api/src/vector_embedding_runner.py)、[vector_embedding_sandbox.py](../../apps/api/src/vector_embedding_sandbox.py)、[index_systemd_embedding.py](../../apps/api/src/index_systemd_embedding.py)、[qdrant_vector_store.py](../../apps/api/src/qdrant_vector_store.py)、[vector_index_worker.py](../../apps/api/src/vector_index_worker.py)，重用單一 Worker／Permit／Fence／Manifest／對帳流程，支援 named `dense`／`sparse` 向量持久化、部分寫入／缺 Sparse／點位錯配／`OverflowError -> point_mismatch` 對帳與接線 `document_publication.hybrid_build_evidence`，保留 `dense_v1` 雜湊／點位／重播相容。
  - **Search API 與契約**：[knowledge_search.py](../../apps/api/src/knowledge_search.py)、[settings.py](../../apps/api/src/settings.py)、[main.py](../../apps/api/src/main.py)、[CONTRACT.md](../api/CONTRACT.md)，實作 `POST /api/v1/knowledge/search`，使用 `LocalOnnxQueryEmbedder`、每次請求簽發單一 Collection `<= 60s` `access: "r"` HS256 JWT、Qdrant 1.13.6 Query API 過濾 `prefetch` + RRF（Sparse 空查詢時降回 Dense-only）、顯式最高分跨模型去重與兩階段 `verify_query_chunks`（`strict_all=False` 後 `strict_all=True`）。
- **實測與獨立覆核**：
  - 單元與 OpenAPI 契約回歸（9 套件）：**84 passed, 17 subtests passed**（`4.74s`）。
  - 真實 PostgreSQL 16 + Qdrant v1.13.6 + BGE-M3 ONNX + `systemd --user` + 舊版 `0022 -> 0023` 保全升級整合測試（`test_m2_04_b_postgres_qdrant.py` + `test_m2_04_a_postgres.py`）：**9 passed, 0 failed, 0 skipped**（`30.89s`）。
  - 差異覆核：AGY 唯讀 `pro` `architect`（`af94fab6-f18b-41af-be06-642a07c39c0a`）與 `security-reviewer`（`6e08da0c-7436-402d-b329-80d096376ead`）最終覆核皆判定 **CONDITIONAL PASS**（P0／P1／P2 各 0 項；放行條件為實跑 B1 官方 Sparse 比對腳本並同步文件與 Gitleaks 掃描，均已於提交前完成）。
- **未實作與剩餘風險**：不實作 M2-04-C（Ask／Ollama／引用）與病毒掃描；正式部署仍須核對 `mode="system"`、專用帳號、私網端點與實體模型目錄（[部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收)）。待交由 Codex 獨立驗收。


## 2026-12-03 M2-04-A 正式結案與 B 交接

- 專案負責人正式核准 A 獨立開發驗收 **PASS**，並放行 B；產品基準 `2d8168131f4df515bb577d5632f1aaa905953a4d`，完整驗收 `cc0f3ea..2d81681`，最終修正複驗 `903be31..2d81681`。Architect、Security Reviewer、主代理均 PASS，P0／P1／P2／P3 均 0。上輪 P2 撤權競態已修正，歷史 FAIL 與後續修正紀錄保留。
- 本輪文件風險：僅記錄既有核准與交接，不修改產品、安全契約或 Migration；無強制升級條件，Migration／資料約束 +0、跨模組或重要 API 契約 +0、規格不明 +0，合計 0。主代理負責文件一致性、差異與機密掃描；不重新執行 A 驗收。
- A 用可信 Hybrid fixture，真實 Build 尚未完成；M2-03 既有 P3 與目標部署門檻不變。舊版 0022 已套用環境不會自動更新函式，需區分是否可重建或另定保留資料的向前升級方案。[測試及角色實際執行證據](TEST_EVIDENCE.md#2026-12-03-m2-04-a-codex-獨立驗收與正式結案)。
- B 由 AGY 依 [交接](M2-04-AGY-HANDOFF.md#agy-接手-m2-04-b) 實作及開發覆核；Codex 負責獨立驗收。本輪不實作 B、不推送、不合併、不部署。


## 2026-12-03 M2-04-A P2 ACL 競態修正與真實 MinIO 驗收補測（dev/m2-04）

- **風險重評**：承接 Codex 對 `903be31d2c706d82aa216c7f0ba3523720acc40c` 之獨立驗收 **FAIL**（P2 × 1 及新版文件 MinIO 驗收缺口）。變更涉及 `0022_m2_04_publication_and_versions.sql` 受控查詢授權函式（Tenant/ACL、Migration、並行快照與鎖序強制升級，維持高風險等級），需由 AGY 唯讀 `pro` `architect` 與 `security-reviewer` 覆核最終差異。
- **P2 ACL 競態重現與最小修正**：
  - **真實 PostgreSQL 16 重現**：於 `list_authorized_publications` / `verify_query_chunks` 持有前序鎖並阻塞於 `vector_index.builds FOR SHARE` 時，另起交易 `INSERT document_acl` 並提交，原實作於 `RETURN QUERY` 重新執行未鎖定 `EXISTS (document_acl)` 導致誤採新 ACL 並放行；且另起交易於查詢提交前 `DELETE document_acl` 並提交後，查詢仍回傳已撤權之機密條文內容（`revoked_before_t1_commit = True`）。
  - **最小修正決策（[0022_m2_04_publication_and_versions.sql](../../apps/api/migrations/versions/0022_m2_04_publication_and_versions.sql)）**：於 `list_authorized_publications` 與 `verify_query_chunks` 在既有 `L6 -> L7 (document_acl FOR SHARE) -> L8 (document_user_acl FOR SHARE)` 步驟中，直接將實際取得 `FOR SHARE` 鎖定之 `document_id` 集合彙整固定至 `allowed_doc_ids` 陣列，並將 `RETURN QUERY` 過濾條件替換為 `d.id = ANY(allowed_doc_ids)`；同時於 `verify_query_chunks` 以單一 `RETURN QUERY` 搭配 `GET DIAGNOSTICS valid_count = ROW_COUNT` 取代雙陳述 `strict_all` 檢查，消除雙陳述間的 READ COMMITTED 快照漂移。不引入全域鎖、不改動外部 API/I/O 契約、不放寬權限邊界。
  - **競態回歸測試（[test_m2_04_a_postgres.py](../../apps/api/tests/test_m2_04_a_postgres.py)）**：`test_p2_acl_race_does_not_adopt_unlocked_acl_or_allow_precommit_revocation` 涵蓋 `verify_query_chunks` 與 `list_authorized_publications`：掃描後於 `L15`/`L17` 鎖阻塞期間新增之未鎖定 ACL 不被採用；查詢交易提交前嘗試 `DELETE document_acl`（獨立 `SET LOCAL lock_timeout = '100ms'` 與參數化 `DELETE`）明確命中 `SQLSTATE 55P03` 被阻擋；查詢提交釋放鎖後 `DELETE` 刪除 1 筆成功且後續查詢立即回 `KnowledgeContextChanged` / 排除該文件。
- **真實 PostgreSQL + 真實 MinIO 新版文件驗收（[test_m2_04_a_minio_postgres.py](../../apps/api/tests/test_m2_04_a_minio_postgres.py)）**：
  - 以一次性真實 PostgreSQL 16（`agent_runtime` LOGIN 角色）與真實 MinIO（`NoDeleteClient` 全程攔截並禁止 HTTP `DELETE`，MinIO IAM Policy 僅授 `ListBucket`/`GetBucketLocation`/`GetObject`/`PutObject`）實測 4 項情境：(1) 既有已發布 `v1` 下透過 `POST /documents/{id}/versions` 上傳 >6 MiB `v2`、真實單一 `PUT` 與 SHA-256 讀回驗證；(2) `PUT` 回覆遺失後同冪等鍵重試改走 `verify` 校驗且零新 `PUT`；(3) 換鍵完成 `v2` 後延遲 `PUT` 寫入退役舊鍵與重送 `finish_upload` 遭 `IdempotencyConflict` 拒絕；(4) 交易提交結果不明之同冪等鍵 HTTP 重送冪等重播 `202` 且不新建 `v3` 或重發 `PUT`。四項皆驗證既有 `v1` 發布關聯（`current_publications`、`documents.current_version`）與 MinIO 物件不受影響，且全程零 `DELETE`。
- **實測與獨立複驗**：
  - 真實 PG 16 + 真實 MinIO 整合測試：**13 passed, 0 skipped**；修復 `55P03` 與 `list_authorized_publications` 測試後 PG 16 回歸：**9 passed, 0 skipped**；單元／OpenAPI 契約回歸：**32 passed**；`0022` `! alembic downgrade -1` 拒斥驗證通過。
  - **雙角色覆核與環境限制揭露**：AGY 唯讀 `architect`（`55710aae-f9dd-43c8-8c68-0195d1bd95ff`，`Model: "pro"`、`EnableWriteTools: false`、`EnableSubagentTools: false`）判定 **PASS**；`security-reviewer`（`1f29fc59-136a-46c4-8608-5764b0255bba`，`Model: "pro"`、`EnableWriteTools: false`、`EnableSubagentTools: false`）初輪抓出 `SET LOCAL` 與 `DELETE` 合併執行導致 `42601` 假陽性判定 **FAIL**，修正為獨立 `execute()` 與 `55P03` 斷言並補齊 `list_authorized_publications` 測試重跑通過後，複核判定 **PASS**。註：AGY `invoke_subagent` 僅暴露 `Model: "pro"`（無獨立推理深度參數），且兩位子代理皆為唯讀未直接執行測試命令，實跑結果由主代理於一次性本地 PG 16 / MinIO 容器驗證。

## 2026-12-03 M2-04-A 實作、安全強化與雙角色獨立覆核（dev/m2-04）

- **風險初評與重評**：命中全部強制升級條件（Tenant／RBAC／ACL、PostgreSQL／MinIO 跨系統交易與 Migration、並行冪等與恢復）及加分項（修改 Migration `+2`、影響 ≥3 模組與 API Contract `+2`，合計 `4`）。先由 AGY 唯讀 `pro` `architect`（`94bb9326`）與 `security-reviewer`（`8ca460a3`）完成前置設計審查（均 `CONDITIONAL PASS`）再動工。
- **實作範圍**：
  - 向前 Migration [0022_m2_04_publication_and_versions.py](../../apps/api/migrations/versions/0022_m2_04_publication_and_versions.py) / [.sql](../../apps/api/migrations/versions/0022_m2_04_publication_and_versions.sql)（`0022_document_publication`，禁用 `offline_mode` 與 `downgrade`）：擴充 `document_versions.upload_operation`、`uq_document_versions_tenant_doc_id_version`；保留原 `upload_recovery.claim`/`finish` 並新增 `claim_version`（不更新 `documents` 列以保全 `auth_epoch`）；精準以目標版本判定換鍵並保留未發布 `stored` 物件遺失回 `P1203 (503)` 契約；建立窄權限 `agent_publication_owner`、`document_publication.hybrid_build_evidence`、`current_publications`（`DEFERRABLE INITIALLY DEFERRED` 同步檢查）與 `get_document_status_info`、`publish`、`list_authorized_publications`、`verify_query_chunks`（支援 `expected_point_ids` 與全陣列強驗證）。
  - API 與授權介面：[document_uploads.py](../../apps/api/src/document_uploads.py)、[documents.py](../../apps/api/src/documents.py)（新增 `POST /documents/{id}/versions`、`POST /documents/{id}/versions/{version_id}/publish`、`GET /documents/{id}/status` 擴充及 `StrictInt` + `extra="forbid"`）、[knowledge_auth.py](../../apps/api/src/knowledge_auth.py) 與 [CONTRACT.md](../api/CONTRACT.md)。
- **實測與獨立複驗**：
  - 單元／OpenAPI 契約（`test_document_upload_api.py`, `test_auth.py`, `test_role_policy.py`）：**32 passed**。
  - 一次性 PostgreSQL 16 整合測試（`test_document_status_postgres.py`, `test_m2_04_a_postgres.py`, `test_document_api_postgres.py`, `test_document_upload_state_postgres.py`, `test_documents_postgres.py`, `test_document_list_postgres.py`）：**8 passed、0 skipped**。
  - 非空 `0021 -> 0022` 存量升級與 `0001 -> 0022` 升級＋`! alembic downgrade -1` 拒斥皆通過。
  - 最終差異覆核：AGY `pro` 唯讀 `architect`（`94bb9326`）與 `security-reviewer`（`8ca460a3`）均判定 **PASS**。
- **未執行／限制**：`test_document_registry_upload_no_delete.py` 因該檔 fixture 硬性斷言 `alembic_version IN ('0012_upload_recovery', '0015_index_auth_consume')` 與 `db`/`minio:9000` 主機名未直接執行，同等 `StoredObjectMissing (503)` 契約已於 `test_m2_04_a_postgres.py` 於 `0022` 環境實測通過；真實 Hybrid Build 證據待 M2-04-B 接線。待交由 Codex 獨立驗收。

## 2026-12-03 M2-04 規格與 A 工作包交接

- 範圍：需求追溯、過度設計檢討、核准決策與契約文件。無產品、Migration 或部署差異。設計涉及租戶／ACL、安全政策、交易／恢復及並行，命中強制升級。重要 API／跨模組 +2，新增規格待定 +2，未修改 Migration／資料約束 +0，合計 4。Codex 主代理定稿，Architect 與 Security Reviewer 以 `gpt-6.1-sol / high` 於文件提交前只覆核本次增量。
- 使用者核准企業內部授權文件不以掃描為發布前置條件、Owner 發布、基礎新版上傳、單一 Hybrid Build、本機 Ollama 與既定品質門檻。[決策及歷史來源](M2-04-DECISIONS.md)、[有效 I/O](M2-04-IO-CONTRACT.md)、[驗收矩陣](M2-04-ACCEPTANCE.md)、[AGY 交接指令](M2-04-AGY-HANDOFF.md)。
- 文件增量覆核 **PASS**。Architect `01a23924-ae42-7460-be73-14d6073921f2` 核對版本恢復、發布 CAS／epoch、單一 Hybrid Build 及 v1 相容。Security Reviewer `01a23924-bef1-7680-850c-c2e4238184b6` 核對內部來源政策、Owner／ACL、發布與模型放行。兩個實際 `turn_context` 皆為 `gpt-6.1-sol / high`。沙箱記錄為 `workspace-write`，Codex 依角色指令唯讀，工具紀錄只有讀取、搜尋及 Git 唯讀操作。已修訂同鍵重播／新鍵建版與發布不變更時的 epoch 語意。具體 SQL 鎖圖、權限矩陣與資產相容交由各包驗證，文件 PASS 不涵蓋產品實作。
- 本輪只交付規格，產品測試待 AGY 實作。M2-03 歷史回歸及驗收沿用於原程式基準。[M2-03 開發驗收](../testing/ACCEPTANCE.md#11-m2-03-embedding-與向量索引開發驗收)。

## 2026-12-03 M2-03 開發驗收結案與本機整合

- 使用者正式接受 M2-03 開發驗收 **PASS**，P0／P1／P2 各 0 項。已驗收程式基準為 `148fdf7a6a0401c2452b70e13babb349a8f90190`，完整範圍 `8d47f4a..148fdf7`。本機 `main` 合併前位於 `8d47f4a`，為已驗收分支的祖先。使用者授權將含本結案文件的 `dev/m2-03` 快轉合併至本機 `main`，合併版本以本機 Git 歷史為準。
- Codex Architect、Security Reviewer 各自以 `gpt-6.1-sol / high` 完成最後增量唯讀複驗，兩角色及主代理均為 **PASS**。剩餘 P2 的異常 2xx 回覆已導入同一 Operation 的讀回對帳。最終覆核實跑專項 **21 passed、0 skipped** 與五個合成 HTTP／SQL 情境，承接既有整合與隔離證據。[實際執行紀錄與測試](TEST_EVIDENCE.md#2026-12-03-m2-03-最終獨立複驗)
- 結案差異限於交接、驗收與 P3 紀錄，風險評分 0，產品程式、測試、Migration 及部署腳本沿用已驗收版本。結案驗證以文件差異、連結、機密掃描及 Git 整合為準，產品測試沿用最終覆核證據。
- [P3 float32 讀回溢位](issues/M2-03-QDRANT-FLOAT32-READBACK-OVERFLOW.md) 保留為非阻斷技術債，維持現有 fail-closed（封閉失敗）行為。
- 目標正式環境依 [部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收) 補核。M2-04 尚未開始，接續入口見 [當前交接](CURRENT_STATE_ARCHIVE.md#m2-04-接續開發)。文件發布及 Cleaner DELETE 仍遵守各自的授權契約。

## 2026-12-03 M2-03 剩餘 P2 修正（Qdrant 2xx 異常 `result` 型別防呆與對帳保護）

- **缺陷重現**：針對 `99d2854` 之 Codex 增量覆核唯一剩餘 P2 缺陷，先於 [test_qdrant_vector_store.py](../../apps/api/tests/test_qdrant_vector_store.py) 與 [test_vector_worker_error_and_reconcile.py](../../apps/api/tests/test_vector_worker_error_and_reconcile.py) 重現 `upsert_manifest_batch`（及 `ensure_collection_verified`）在 HTTP 2xx 下遇到 `result` 為 `null` / 陣列 / 字串時拋出 `AttributeError`（**10 failed**），導致 Worker 跳過對帳並誤判為 `permanent_error`。
- **最小必要修正**：於 [qdrant_vector_store.py](../../apps/api/src/qdrant_vector_store.py) `ensure_collection_verified` 與 `upsert_manifest_batch` 顯式驗證 `result`（及 `config` / `params`）為 `dict`，不符結構時明確拋出 `QdrantWriteUnknownError`（不使用廣泛 `except Exception` 或 `except AttributeError`），保留原 `operation_id` 進入既有讀回對帳流程；未改變既有授權錯誤、Collection 錯配、有限重試與撤權契約。
- **實測與獨立覆核**：
  - 單元回歸（7 套件）：**66 passed, 33 subtests passed**（`3.20s`，涵蓋 `result=None`/`[]`/`"ok"`/缺欄/`status="failed"` 與 Worker 異常 2xx 後分別走讀回一致、讀回 `read_failed`、讀回 `point_mismatch` 之呼叫次數、`operation_id` 與 SQL 狀態轉移驗證）。
  - PG 16 + Qdrant v1.13.6 + 真實 BGE-M3 整合與故障回歸（`task-340`）：**15 passed**（`98.43s`，0 skipped）。
  - AGY `pro` 唯讀 `architect`（`be56b96f`）與 `security-reviewer`（`f563471a`）差異覆核皆判定 **PASS**。
- **剩餘限制**：目標部署環境專用非 root Worker 帳號、`sudoers` 與目標主機管理面失聯驗證已列為部署前必要條件（不阻斷本機開發分支合併）；待交由 Codex 原覆核 Session 進行本項 P2 增量複驗。

## 2026-12-02 M2-03 正式 `systemd --system` 實機驗收與 PG/Qdrant 整合故障回歸通過

- **修正 `list-unit-files` 預檢誤拒（`0d3ece7`）**：實機測試發現 `systemd 255` 於 `systemctl --system list-unit-files 'eaia-vector-embedding-*.service'` 無匹配結果時回傳退出碼 `1`，已改為不帶樣式執行並以 `grep` 篩選（仍保留管理面失聯之非零偵測），確認負向測試 **6 passed** 與 `PREFLIGHT_ONLY=1` 實機預檢通過。
- **正式 `systemd --system` 實機驗收（`0d3ece7` — PASS）**：專案負責人手動授權執行 `sudo bash scripts/testing/run_vector_systemd_system_acceptance.sh`（映像 manifest `sha256:4487698c381bf5314c4e6ad9d3b473469075319dc6ee8b8cedeee39672664a26`），全部通過並已核對 `/var/lib/eaia-embedding-worker`、`/usr/local/libexec/eaia-vector-embedding-systemd`、`/usr/local/lib/eaia-vector-embedding` 與 `/run/systemd/transient/eaia-vector-embedding-*` 皆已乾淨清除：
  - `PASS: systemd --system + RootDirectory + MemoryDenyWriteExecute=yes 真實 BGE-M3 推論與直接 cgroup 空檢回收通過`
  - `PASS: 核心硬截止強制終止觸發並直接驗證 cgroup 回收 (unit=eaia-vector-embedding-9990cbe0bf6a4e10b73806831bde1f01.service, inv=e2f4e7b7d43749859eaf28abdbaae9e8, exc=TimeoutError, ExecMainCode=2, ExecMainStatus=9, Result=signal)`（已滿足 `parent_kill_fallback=False`、`RuntimeMaxUSec >= 5_000_000` 及直接 cgroup 空檢）
  - `PASS: 持久 Fence 阻擋未知回收狀態啟動 (previous embedding cleanup unconfirmed)`
- **PG 16 + Qdrant v1.13.6 + 真實 BGE-M3 整合與故障回歸重跑（`task-304` — PASS）**：於一次性 PG 16（`0021`）+ Qdrant `v1.13.6`（`JWT_RBAC=true`）+ 私有 mount namespace（`db -> 127.0.0.1`）重跑 [test_vector_manifest_persistence_postgres.py](../../apps/api/tests/test_vector_manifest_persistence_postgres.py)（7 項）、[test_vector_e2e_real_bge_m3.py](../../apps/api/tests/test_vector_e2e_real_bge_m3.py)（4 項）、[test_vector_e2e_postgres_qdrant.py](../../apps/api/tests/test_vector_e2e_postgres_qdrant.py)（1 項）與 [test_vector_os_fault_recovery_postgres.py](../../apps/api/tests/test_vector_os_fault_recovery_postgres.py)（3 項），共 **15 passed**（`101.64s`，0 skipped）。
- **適用範圍與剩餘限制**：真實管理面失聯（`unshare -Ur -m`）與實際程序佔用 cgroup 測試係於 `systemd --user` 隔離環境實測；正式 `systemd --system` 實機係以 `sudo` 執行（Sandbox 內部採 `User=65534/Group=65534` 與 `RootDirectory` 隔離），目標部署之專用非 root Worker 帳號與 `sudoers` 規則待目標環境補核；官方數值對照（`task-1283`）維持 PASS；待交由 Codex 原覆核 Session 執行最終增量差異複驗。

## 2026-12-02 M2-03 四項阻斷缺陷修正、管理面失聯補證與雙角色獨立覆核

- **前置審查**：由 AGY `pro` 唯讀 `architect`（`be56b96f`）與 `security-reviewer`（`f563471a`）完成前置設計與安全審查（均為 **CONDITIONAL PASS**）。
- **1. 正式驗收腳本 Fence 保全修正**：更新 [run_vector_systemd_system_acceptance.sh](../../scripts/testing/run_vector_systemd_system_acceptance.sh) 與 [vector-embedding-systemd](../../scripts/deployment/vector-embedding-systemd)，將前置檢查（含懸空 symlink、移除 `|| true` 遮蔽、既有 unit/job/cgroup）移至任何建立操作之前；改採原子 `mkdir` 與 `O_CREAT | O_EXCL | O_NOFOLLOW` 並追蹤 `CREATED_*` 旗標；僅於確認無 `embedding.pending` 且安全回收時清理本輪資源，發生 `EmbeddingCleanupUnconfirmed` 時保留封鎖狀態。新增 [test_vector_acceptance_fence_preservation.py](../../apps/api/tests/test_vector_acceptance_fence_preservation.py) 負向測試 **6 passed**。
- **2. Qdrant 混合缺點與不一致修正**：於 [qdrant_vector_store.py](../../apps/api/src/qdrant_vector_store.py) 新增 `_strict_json_equal`（防 `bool == int`），於 `reconcile_manifest_batch` 先檢驗所有已存在點位之完整 payload 與 float32 向量並偵測 `extra_points`，任一不符立即回傳 `mismatch(point_mismatch)`，僅在既有點全數相符時才對缺點回傳 `unknown(missing_points)`；於 [vector_index_worker.py](../../apps/api/src/vector_index_worker.py) 將 `ensure_collection_verified` 移入 `if not leaf_ops:` 分支，確保混合缺點／不一致不重送 `upsert`、不覆寫既有點、不完成 Build。先重現失敗後修正驗證通過。
- **3. Qdrant HTTP 錯誤分類修正**：區分 `QdrantAuthorizationError`（401/403）、`QdrantCollectionNotFoundError`（404）、`QdrantCollectionMismatchError`（400/422）、`QdrantConflictError`（409，建表併發重讀）與 `QdrantWriteUnknownError`（408/429/5xx／傳輸錯誤）；移除 `upsert_manifest_batch` 與 `reconcile_manifest_batch` 對授權／錯配錯誤的吞噬；強化 `_extract_sqlstate` 有界因果鏈以防 DB `42501` 被遮蔽；對帳遇 `read_failed` 保留 `processing + frozen` 與原 `operation_id`。新增 [test_vector_worker_error_and_reconcile.py](../../apps/api/tests/test_vector_worker_error_and_reconcile.py) **4 passed**。
- **4. 硬截止誤判修正與真實管理面失聯補證**：於 [index_systemd_embedding.py](../../apps/api/src/index_systemd_embedding.py) `_PROPERTIES` 新增 `Result`、強化 `_reap()` 捕捉 `Exception`（含 `ValueError`）fail-closed、於 `_kill_and_reap` 呼叫 `_stop_unit` 前採樣記錄 `parent_kill_fallback` 與 `ExecMainCode`/`ExecMainStatus`/`Result`；驗收腳本案例 B 移除 `except Exception` 遮蔽，嚴格斷言核心 `SIGKILL` (`parent_kill_fallback=False`) 與直接 cgroup 空檢。於 [test_index_systemd_embedding.py](../../apps/api/tests/test_index_systemd_embedding.py) 補齊 `unshare -Ur -m` 真實管理面失聯測試與實際程序占用 cgroup 測試，並校正 [test_vector_os_fault_recovery_postgres.py](../../apps/api/tests/test_vector_os_fault_recovery_postgres.py) 之「Worker 父程序死亡」說明。
- **實測與獨立覆核**：8 個測試套件完整回歸實測 **70 passed, 33 subtests passed**（`task-228`）；AGY `pro` 唯讀 `architect` 與 `security-reviewer` 最終差異覆核均為 **CONDITIONAL PASS**（無剩餘程式碼 Blocker）。**剩餘限制**：(a) 原 `4966f1c` 正式 `systemd --system` PASS 宣稱已撤銷，待專案負責人手動授權執行新版 `sudo bash scripts/testing/run_vector_systemd_system_acceptance.sh`；(b) 待交由 Codex 執行受影響差異獨立複驗。

## 2026-12-02 M2-03 官方 `FlagEmbedding` / PyTorch 數值一致性對照通過

- **獨立 CPU venv 與版本相容性驗證**：於 Git 外部 `/tmp/eaia-flagembedding-venv` 建立獨立測試環境，安裝純 CPU 版 `torch==2.6.0+cpu`、`FlagEmbedding==1.4.2`、`transformers==5.25.0` 並維持與正式環境一致的 `onnxruntime==1.32.0`、`tokenizers==0.23.3`、`numpy==2.4.4`（不污染正式 Python 環境，亦不將套件或權重納入 Git）。
- **固定版本模型下載與配置核對**：於 `/tmp/eaia-models/bge-m3-ref-5617a9f6` 下載固定 `revision=5617a9f61b028005a4858fdac845db406aefb181` 的官方 `BAAI/bge-m3`（`pytorch_model.bin` SHA-256 `b5e0ce3470abf5ef3831aa1bd5553b486803e83251590ab7ff35a117cf6aad38`）；確認 `1_Pooling/config.json`（`pooling_mode_cls_token: true`、`word_embedding_dimension: 1024`）、`sentencepiece.bpe.model` 與 `special_tokens_map.json` 與 ONNX 資產完全一致。
- **離線數值對照實測（`task-1283` — PASS）**：更新並於離線模式執行 [verify_bge_m3_numerical_parity.py](../../scripts/testing/verify_bge_m3_numerical_parity.py)（`use_fp16=False`、CLS pooling + float32 L2）：6 筆確定性文句全部通過事前門檻，向量維度 1024、Cosine similarity `0.9999999655874425 ～ 1.0000000485062548`（門檻 `>= 0.9999`）、L2 誤差 `1.3058e-06 ～ 1.7904e-06`（門檻 `<= 0.015`）、最大絕對誤差 `1.3784e-07 ～ 2.1234e-07`（門檻 `<= 0.005`）。
- **剩餘限制**：僅餘 Codex `gpt-6.1-sol / high` 最終獨立覆核（**NOT TESTED**，待交由 Codex 執行最終覆核）。

## 2026-12-01 M2-03 正式 `systemd --system` 實機驗收通過（**2026-12-02 更正：INVALIDATED / REQUIRES RE-RUN**）

> **[2026-12-02 紀錄更正]**：經 Codex 獨立覆核指出，當時腳本存在 `cleanup()` 覆寫既有 Fence、`except Exception` 吞噬 `AssertionError` 及未區分核心 `SIGKILL` 與父程序補救強殺等誤判問題，故本條歷史 PASS 宣稱已撤銷並重新標示為 **INVALIDATED / REQUIRES RE-RUN**；已於 2026-12-02 修正腳本與執行器，待手動授權 `sudo` 重跑新版腳本。

- **正式 `systemd --system` 實機隔離驗收**：修正 [run_vector_systemd_system_acceptance.sh](../../scripts/testing/run_vector_systemd_system_acceptance.sh) 之 `STATE_DIR`（`/var/lib/eaia-embedding-worker`）、`encode_vector`、`SystemdEmbeddingExecutor.run_batch` 呼叫與 `permit_hook` 絕對時間戳後，由專案負責人於本機 WSL2 以 `sudo bash scripts/testing/run_vector_systemd_system_acceptance.sh` 實測通過（映像 manifest `sha256:4487698c381bf5314c4e6ad9d3b473469075319dc6ee8b8cedeee39672664a26`）：驗證 `systemd --system` + `RootDirectory` + `MemoryDenyWriteExecute=yes` 下真實 `BAAI/bge-m3` ONNX 載入推論與 `cgroup v2 populated 0` 回收、核心硬截止強制終止與回收、持久 Fence 阻擋未知回收狀態啟動及自動清理。**狀態：PASS**。
- **剩餘限制**：官方 `FlagEmbedding` / PyTorch 數值對照仍待人工授權於獨立 venv 安裝套件與權重（**BLOCKED**）；Codex `gpt-6.1-sol / high` 最終獨立覆核待執行（**NOT TESTED**）。

## 2026-12-01 M2-03 剩餘環境驗收準備與真實 OS／PG 故障復原驗證

- **正式 `systemd --system` 驗收腳本準備**：確認 WSL `systemd` 為 `running`、`/sys/fs/cgroup` 為 `cgroup2`，惟缺 `sudo` 部署路徑；撰寫 [run_vector_systemd_system_acceptance.sh](../../scripts/testing/run_vector_systemd_system_acceptance.sh)（涵蓋建置匯出 `rootfs`、`RootDirectory`、`MemoryDenyWriteExecute=yes`、真實 BGE-M3 載入推論、核心硬截止 `SIGKILL`、`cgroup v2 populated 0` 與持久 Fence，不修改 `sudoers` 並於結束後自動清理）。**狀態：NOT TESTED（待人工授權 `sudo` 執行）**。
- **官方 `FlagEmbedding` / PyTorch 數值對照腳本準備**：撰寫 [verify_bge_m3_numerical_parity.py](../../scripts/testing/verify_bge_m3_numerical_parity.py)，固定 `FlagEmbedding==1.3.4`、`torch==2.5.1`、`transformers==4.46.3`、`BAAI/bge-m3` (`5617a9f61b028005a4858fdac845db406aefb181`)、6 筆確定性文句、CLS pooling + float32 L2 與事前誤差門檻（`cos >= 0.9999`、`l2_diff <= 0.015`、`max_abs_diff <= 0.005`）。**狀態：BLOCKED（待人工授權於獨立 venv 安裝套件與權重）**。
- **真實 OS 程序 `SIGKILL` 與真實 PG 斷線復原實測**：新增 [vector_worker_fault_harness.py](../../apps/api/tests/vector_worker_fault_harness.py) 與 [test_vector_os_fault_recovery_postgres.py](../../apps/api/tests/test_vector_os_fault_recovery_postgres.py)，實測：`test_real_os_sigkill_after_qdrant_write_and_cross_process_reconcile`（獨立 OS 子程序於 Qdrant 寫入後遭 `os.kill(SIGKILL)`，由全新獨立 OS 子程序精確對帳同一 `operation_id` 完成）、`test_real_pg_terminate_backend_before_and_after_qdrant_write`（PG 端 `pg_terminate_backend` 真實 `57P01` 斷線於寫入前轉 `retry_wait`、寫入後保留 `processing + frozen` 並跨程序完成）、`test_real_control_plane_loss_sigkill_and_persistent_fence_blocks_restart`（Embedding 執行中遭 `SIGKILL` 後 `embedding.pending` 持久 Fence 阻擋重啟）。實測結果：`task-1180` **3 passed**（`24.05s`）。**狀態：PASS**。

## 2026-12-01 M2-03 第二輪覆核修正（Manifest 重播、暫時性 DB 錯誤與 Migration 適用邊界）

- **Manifest 合法重播修正**：先於 [test_vector_manifest_persistence_postgres.py](../../apps/api/tests/test_vector_manifest_persistence_postgres.py) 建立真實 PostgreSQL 重現測試（同租戶不同 Build 與跨租戶），重現 `已凍結清單區塊內容重播衝突`（`22023`）；再於 [0021_vector_manifest_persistence.sql](../../apps/api/migrations/versions/0021_vector_manifest_persistence.sql) 將 `mc0.tenant_id = sc.tenant_id AND mc0.build_id = curr_build.id` 下推至子查詢後執行 `FULL OUTER JOIN`。驗證雙租戶雙 Build 重播回傳 `replayed`，竄改 `point_id`/`vector_f32`/`manifest_hash` 仍拋 `22023`。
- **暫時性資料庫錯誤例外分類與階段拆分**：於 [vector_index_worker.py](../../apps/api/src/vector_index_worker.py) 新增 `_extract_sqlstate`、`_classify_worker_exception`、`_retry_job_best_effort` 與 `_handle_worker_exception`；優先判定 `EmbeddingCleanupUnconfirmed`（保護 `block_execution` 遭遇 `DBAPIError` 亦不釋放租約）、`42501`/`PermissionError`（`authorization_revoked`，不為 `OperationalError` 所遮蔽）、`TimeoutError`/`StageStartupExpired`（`watchdog_timeout`）、白名單暫時性 DB 錯誤（`08*`/`53*`/`40001`/`40P01`/`55P03`/`57014`/`57P01`/`57P02`/`57P03`，排除 `55000`/`22023`）及 `QdrantWriteUnknownError`（排除 `QdrantCollectionMismatchError`）。拆分 `_prepare_qdrant_operation`（寫入前遇暫時性錯誤轉 `retry_wait`）與 `_execute_prepared_qdrant_write` / `_reconcile_unfinished_body`（寫入後遇暫時性錯誤保留 `processing` + `frozen` build）；修正 `_complete_build_with_reconcile` 遇 `42501` 必轉 `revoked`、雙斷線時保留 `processing`。
- **0021 Migration 升級適用條件**：確認目前專案處於 M2-03 開發與驗收階段（文件發布契約尚未切換 `current_version`），無須保留之 `0020` 正式營運向量資料；維持 `0021` 維護視窗內無進行中作業與 `vector_index.manifests` 為空之前置檢查（不自行刪除既有資料），不擴大為通用歷史資料遷移工具。
- **實測結果**：
  - `task-1110`（乾淨 `0020 -> 0021` 升級、`! downgrade -1` 拒斥、PostgreSQL 16 + Qdrant `v1.13.6` + 真實 BGE-M3）：含多租戶／多 Build 重播與真實 `before_cursor_execute` SQL 故障注入（含 `seen_double_fault` 雙重故障斷言）共 **12 passed**（`80.95s`）。
  - `task-1096`（單元 + 真實 `systemd --user` + `libindex_parser_guard.so` + BGE-M3）：6 套件共 **53 passed, 33 subtests passed**（`22.03s`，0 skipped）。
- **獨立覆核與剩餘限制**：AGY `pro` 唯讀 `architect`（`db060ed5`）與 `security-reviewer`（`8c7ae49d`）皆判定 **CONDITIONAL PASS**（無剩餘 P0/P1/P2 Blocker；`architect` 所提 Step 3 測試遮蔽條件已修正並通過 `task-1110` 重跑驗證）。保留需人工授權或目標環境實測之限制：(a) WSL 無 passwordless `sudo`，未實測 `mode="system"` + `RootDirectory` + `MemoryDenyWriteExecute=yes`；(b) 離線無 `torch` / `FlagEmbedding`，未實測官方 dense 向量數值對照；(c) 本輪無 Codex `gpt-6.1-sol / high` 覆核紀錄（待交由 Codex 複驗）。

## 2026-12-01 M2-03 0021 覆核修正（P1-1～P1-3 與 P2-1）

- **P1-1 DB／Worker 租戶、模型與 Collection 強制綁定**：實作 [0021_vector_manifest_persistence.py](../../apps/api/migrations/versions/0021_vector_manifest_persistence.py) 與 [0021_vector_manifest_persistence.sql](../../apps/api/migrations/versions/0021_vector_manifest_persistence.sql)（禁用 `offline_mode` 與降版），新增 `vector_index.model_registry`（12 hex 唯一前綴、`ENABLE ALWAYS` 觸發器、`agent_vector_owner` 僅 `SELECT`、預先登錄 `BAAI/bge-m3` `onnx-local` `5617a9f61b028005a4858fdac845db406aefb181` `spec_hash=416983be0c46060c5ef1831578ca758911ecc5ee262f79fc46c5326fc8d9c137`）、`worker_runtime_binding`、更新 `accept_internal`（維持 `SECURITY INVOKER` 與原簽章）與 `claim(..., p_expected_model_spec_hash)`、強化 `begin_qdrant_operation` 強制檢驗授權 `vec_<tenant>_<prefix12>` collection，並於 [vector_index_worker.py](../../apps/api/src/vector_index_worker.py) 啟動與階段前強制交叉驗證。
- **P1-2 消除 `systemd` 執行隔離旁路**：自 `VectorIndexWorker` 移除 `provider`/`runner` 注入參數；於 [index_systemd_embedding.py](../../apps/api/src/index_systemd_embedding.py) 與 `VectorIndexWorker` 對 `mode="user"` 實施雙重顯式 `allow_user_mode_for_tests=True` 檢查，鎖定 `mode="system"` 部署路徑與 `state_dir`，並新增 `resolved_host_manifest_path()` 搭配 `O_NOFOLLOW` 與 symlink 拒斥。
- **P1-3 不可變完整 Manifest 持久化與重啟對帳**：於 `vector_index.manifests` 新增 `parser_version`/`chunker_version`/`dimensions`，建立 `vector_index.manifest_chunks`（`vector_f32 bytea STORAGE EXTERNAL`、零明文、`ENABLE ALWAYS` 不可變、非特權零存取權）並撤銷舊 `record_manifest` 執行權；新增 `record_manifest_with_chunks`、`load_manifest_for_reconcile` 與 `list_build_operations`；於 [vector_manifest.py](../../apps/api/src/vector_manifest.py) 新增 `PersistedChunk` 與 `rebuild_manifest_from_persisted`（直接驗證 raw `bytes`、`point_id` 與 `manifest_hash` 而不重新正規化）；於 `VectorIndexWorker` 實作 `reconcile_unfinished_operation`（涵蓋 `reconcile_build` 前置對帳、過期 `qdrant_write` permit 補發及 `missing_points` 局部重送）。
- **P2-1 多世代 `reconcile_build` 對帳修正**：更新 `reconcile_build` 排除已被 `supersedes_operation_id` 取代的歷史節點並新增回傳 `completed_build_id`，於 `_complete_build_with_reconcile` 與 `reconcile_unfinished_operation` 改驗 `completed_build_id == build_id`，消除較新 `rebuild` 更新 `candidate_heads` 造成的誤判。
- **實測結果**：
  - `task-905`（PostgreSQL 16 + Qdrant `v1.13.6` + 真實 BGE-M3）：`alembic upgrade head`（升至 `0021_vector_manifest_persistence`）成功、`! alembic downgrade -1` 拒斥降版；[test_vector_manifest_persistence_postgres.py](../../apps/api/tests/test_vector_manifest_persistence_postgres.py)（5 項）+ [test_vector_e2e_real_bge_m3.py](../../apps/api/tests/test_vector_e2e_real_bge_m3.py)（4 項）+ [test_vector_e2e_postgres_qdrant.py](../../apps/api/tests/test_vector_e2e_postgres_qdrant.py)（1 項）共 **10 passed**（`58.24s`）。
  - `task-934`（單元 + 真實 `systemd --user` + `libindex_parser_guard.so` + BGE-M3）：`test_index_systemd_embedding.py` 等 6 套件共 **53 passed, 33 subtests passed**（`22.97s`，0 skipped）。
- **獨立覆核與剩餘限制**：AGY `pro` 唯讀 `architect`（`573b9270`）與 `security-reviewer`（`545dde70`）對定稿完整差異均給出 **CONDITIONAL PASS**（無剩餘 P0/P1 Blocker）。保留非阻斷追蹤項：P2（`process_job` 暫時性連線錯誤走 `_cancel_lease_best_effort` 過度收斂為 `revoked`）與 P3（`reconcile_unfinished_operation` `prepared -> submitted` 過期許可過渡、測試註解 `0020` 字樣、交叉模型過濾直接斷言補測）。剩餘正式環境限制：(a) WSL 無 passwordless `sudo`，未實測 `mode="system"` + `RootDirectory` + `MemoryDenyWriteExecute=yes`；(b) 離線無 `FlagEmbedding` / PyTorch 數值對照；(c) 本輪無 Codex `gpt-6.1-sol / high` 覆核紀錄（待交由 Codex 複驗）。

## 2026-12-01 M2-03 真實 BGE-M3 ONNX、systemd 隔離執行器與 Worker 原子對帳整合

- **真實離線 BGE-M3 模型整合**：於 Git 外部下載並逐檔驗證 `BAAI/bge-m3` ONNX（`MIT`，revision `5617a9f61b028005a4858fdac845db406aefb181`，8 檔完整 SHA-256 與 manifest，模型權重不入 Git；`.gitignore` 新增排除 `*.onnx` / `*.onnx_data` / `*.safetensors` / `*.bin` / `*.pt` / `sentencepiece.bpe.model` / `models/`）。依 [embedding-requirements.txt](../../apps/api/embedding-requirements.txt) 釘選 `onnxruntime==1.32.0`、`tokenizers==0.23.3`、`numpy==2.4.4`。修正 [vector_embedding_runner.py](../../apps/api/src/vector_embedding_runner.py) 改用 `add_session_config_entry("session.intra_op.allow_spinning", "0")` / `inter_op`、單執行緒環境變數、`no_padding()` 與 `O_NOFOLLOW | O_CLOEXEC` / `lexists`。
- **systemd 隔離執行器與沙箱**：實作 [index_systemd_embedding.py](../../apps/api/src/index_systemd_embedding.py)、[vector_embedding_sandbox.py](../../apps/api/src/vector_embedding_sandbox.py)、[embedding_runner.Dockerfile](../../apps/api/embedding_runner.Dockerfile) 與 [vector-embedding-systemd](../../scripts/deployment/vector-embedding-systemd)。對齊 M2-02 `worker.lock` + `embedding.pending` + `fsync` 持久 fence、`PREPARED` -> `permit_hook` -> `ARM(deadline_ns, challenge)` -> `libindex_parser_guard.so`（`PR_SET_DUMPABLE=0`、`CLOCK_MONOTONIC` 核心 `SIGKILL`、`TSYNC` seccomp）-> `READY` -> 原子放行文字，並確認 `cgroup.events` `populated 0` 與 `cgroup.procs` 為空後才清除 `embedding.pending`。
- **Worker 整合與安全強化**：更新 [vector_index_worker.py](../../apps/api/src/vector_index_worker.py)，強制 `_assert_safe_engine`（`echo=False`、`hide_parameters=True`、禁止 `sqlalchemy.engine` / `sqlalchemy.engine.Engine` / `db_engine.logger` `DEBUG`）且於 `read_chunk_batch` 前重驗；將 `ARM` 硬截止嚴格綁定至 DB `stage_permit` 與 `lease` 剩餘期（移除向上夾限，剩餘不足直接拒絕）；區分 `reconcile_qdrant_operation` 與 `complete_build` 交易、補齊 `OperationalError`/`InterfaceError` 時以新連線呼叫 `reconcile_build` 對帳與撤權／失敗 `cancel_lease` 收斂。
- **實測結果**：
  - `embedding_runner.Dockerfile` `docker build` + `python3 -IB -c "import ctypes, src.vector_embedding_sandbox; ..."` 驗證通過（`dockerfile_ok`）。
  - 單元與執行器回歸（含 `test_index_systemd_embedding.py` 11 項）：**51 passed, 33 subtests passed**（`23.81s`），涵蓋真實 BGE-M3 + `systemd --user` + `libindex_parser_guard.so`、64 chunks TSYNC seccomp、>512 tokens/NUL 拒斥、fence 邊界、核心 `SIGKILL` 及 `vector-embedding-systemd` `cgroup2fs` 檢查。
  - 真實 BGE-M3 + `systemd --user` + PG (`0020`) + Qdrant `v1.13.6` (`JWT_RBAC=true`) E2E（[test_vector_e2e_real_bge_m3.py](../../apps/api/tests/test_vector_e2e_real_bge_m3.py) + [test_vector_e2e_postgres_qdrant.py](../../apps/api/tests/test_vector_e2e_postgres_qdrant.py)）：**5 passed**（`33.31s`），涵蓋 `initial`/`rebuild`、跨租戶 403 與 `DELETE col_a` 403、撤權 `42501` 零放行與租約收斂、回收不明寫入 `execution_blocks` 並跨重啟阻擋、2 秒短租約拒絕、Logger 漂移拒斥、Qdrant `QdrantWriteUnknownError` 對帳與 `complete_build` 已提交／未提交 `reconcile_build` 對帳。
- **獨立覆核與剩餘限制**：經 AGY `pro` 唯讀 `architect` 與 `security-reviewer` 多輪審查與三次／最終修補覆驗，兩位最終結論皆為 **CONDITIONAL PASS**（無剩餘程式碼 Blocker）。保留至最終交接與 Codex 驗收的限制：(a) WSL 無 passwordless `sudo`，尚未實機執行 `mode="system"` + `RootDirectory` + `MemoryDenyWriteExecute=yes`（建置 `--system` rootfs 時須將 `src` 安裝至系統 `site-packages`）；(b) 離線環境未安裝 `FlagEmbedding` / PyTorch 數值對照；(c) 本輪由 AGY `pro` 執行覆驗，未取得 Codex `gpt-6.1-sol / high` 覆核紀錄。

## 2026-12-01 M2-03 0020 向量處理、Embedding 執行器與 Qdrant 端對端整合

- 完成 `0020_vector_processing` 前置雙角色設計（AGY `pro` `architect` 與 `security-reviewer` 皆為 CONDITIONAL PASS），實作 [0020_vector_processing.py](../../apps/api/migrations/versions/0020_vector_processing.py) 與 [0020_vector_processing.sql](../../apps/api/migrations/versions/0020_vector_processing.sql)，包含 `execution_blocks`、`stage_permits`、`manifests`、`operations`、`candidate_heads`、`public.document_chunks` 不可變觸發器與 8 支受控 Worker RPC。
- 實作本機離線 Embedding 執行器與持久清理 fence（[vector_embedding_runner.py](../../apps/api/src/vector_embedding_runner.py)）、Qdrant `v1.13.6` 寫入與逐點 float32 讀回對帳（[qdrant_vector_store.py](../../apps/api/src/qdrant_vector_store.py)）及單租戶向量 Worker 編排器（[vector_index_worker.py](../../apps/api/src/vector_index_worker.py)）。
- 實測結果：PostgreSQL 隔離測試 **6 passed**（`0019 -> ! --sql -> 0020 -> ! downgrade -1` 退出 0）；Python 單元測試 **27 passed, 17 subtests passed**；真實 PostgreSQL (`0020`) + 真實 Qdrant `v1.13.6` (`JWT_RBAC=true`) 隔離端對端測試 **1 passed**（涵蓋 `initial`、`rebuild`、collection-scoped `prw` JWT 403 隔離與發布欄位未更動）。
- AGY `pro` 雙角色最終覆核皆為 **CONDITIONAL PASS**，已依條件修正 `0020` `WITH RECURSIVE` 多跳對帳鏈、`begin_qdrant_operation` 重播／防拆分、`reconcile_qdrant_operation` 鎖序、`block_execution` 租約查詢、Postflight 欄權限與 Python 用戶端／Worker 防護並完成全數重測。已知未完成／驗收限制：1) BGE-M3 2.29 GB ONNX 模型檔與 `onnxruntime`/`tokenizers` 尚未下載安裝，真實模型推論與 `systemd` 隔離子程序／cgroup 硬截止實測仍待目標環境補齊（目前未達正式資料放行條件）；2) 本輪獨立審查由 AGY `pro` 唯讀子代理執行，無法提供原 Codex `gpt-6.1-sol / high` 覆核證據。

## 2026-12-01 M2-03 0019 單租戶 Worker 領用實作與測試

- 接續 `6ff7977`，於 AGY 環境由 `architect` 與 `security-reviewer`（`Model: "pro"`、唯讀 `EnableWriteTools: false`）完成 0019 工程與資安前置設計（皆為 CONDITIONAL PASS）。
- 實作 [0019_vector_worker_claim.py](../../apps/api/migrations/versions/0019_vector_worker_claim.py) 與 [0019_vector_worker_claim.sql](../../apps/api/migrations/versions/0019_vector_worker_claim.sql)，新增 `agent_vector_worker`、`worker_login_identities`、`worker_bindings`、`builds`、`leases`、`scope()`、`lock_source()` 及 `worker_ready` / `candidates` / `claim` / `retry_job` / `cancel_lease` / `reconcile_lease`，並補強 `0018` `accept_internal()` 雙向角色互斥。
- 一次性 PostgreSQL 隔離測試（[test_vector_worker_claim_postgres.py](../../apps/api/tests/test_vector_worker_claim_postgres.py)）：基本與擴充安全測試 **18 passed、3 deselected**；並發與鎖等待測試 **3 passed、18 deselected**；`0018 -> ! --sql -> 0019 -> ! downgrade -1` 檢查退出 0。AGY `pro` 雙角色二次差異覆驗：`architect` **PASS**、`security-reviewer` **CONDITIONAL PASS**（唯一條件為補齊 `accept_internal` 負向測試避開 `42501` 遮蔽，已修正並重跑 **18 passed, 3 deselected**）。受限於 AGY 環境，本輪無法提供原 Codex `gpt-6.1-sol / high` 獨立覆核證據，列為驗收限制。

## 2026-12-01 M2-03 第二次額度交接

- 0017 已提交 `316d141`，0018 已提交 `108d39a`；兩者各自的隔離測試、雙 Sol 最終覆核及 Gitleaks 結果見下方及 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)。
- 官方五小時視窗剩餘 15% 時停止啟動新工作。0019 的單租戶 Worker metadata claim／lease／retry／cancel 僅進入前置設計；Security Reviewer 為 CONDITIONAL PASS，必要條件記於 [I/O 契約](M2-03-IO-CONTRACT.md)。Architect 工程契約尚待收斂，未開始 0019 Migration。該契約與本交接更新尚未提交。
- 本機 BGE-M3 ONNX 模型與執行環境尚未下載或測試；合成資料依賴實驗已取得雙角色前置允許。真實文件處理、Qdrant 寫入／對帳、重建及發布未完成，不得宣稱 M2-03 驗收通過。

## 2026-12-01 M2-03 受控接受

- 0018 新增不可變 admission 收據及初次／重建受控接受，沿用可信多租戶 API runtime；舊靜態資料不因存在而獲得接受證據。原 Session 結束不撤銷已接受 initial 工作，rebuild 需原 actor 的有效新 Session 及目前授權。
- Security Reviewer 發現危險角色鏈漏拒 `agent_auth_epoch_owner`，已修正並補角色繼承測試；兩位 Sol High 就鎖序收斂，修正後對完整差異均 **PASS**。Architect 建議日後以 rebuild 增加停權等獨立負向案例，列非阻擋補強。
- 主代理於一次性 PostgreSQL 執行基本測試 **15 passed、6 skipped**；在另一資料庫執行被略過的並行／等待測試 **6 passed、15 deselected**。線上升級、離線升級與降版拒絕檢查退出 0。[證據](TEST_EVIDENCE.md)
- 本機模型程序僅完成雙角色前置設計，合成依賴實驗獲准但尚未執行。[候選設計](M2-03-EMBEDDING-RUNNER.md)；正式資料放行、Worker claim、Qdrant 寫入與發布均尚未完成。

## 2026-12-01 M2-03 靜態 metadata 複驗

- 恢復時官方五小時視窗剩餘 99%，工作樹接續前次 0017 草稿。依 Architect 意見補強 request／grant 去重、跨租戶 FK、rebuild、來源受引用保護及不可變測試，兩位 Sol High 對最終差異複驗均通過。
- 主代理執行一次性 PostgreSQL 隔離測試 **4 passed**；先前執行器驗證線上升級與離線／降版拒絕並退出 0。既有 0016 租約專項 **29 passed、37 deselected**，並檢查 head 升級；詳細適用範圍見 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)。
- 0017 只建立靜態 metadata 與保護約束，不核發授權、領用、讀取文字、寫入 Qdrant 或發布版本。後續受限工作生命週期、模型硬截止與回收、實際向量寫入／對帳及完整驗收仍待完成。

## 2026-11-30 M2-03 啟動與前置設計

- 工作樹原先乾淨；本機 `main`、既有 `dev/m2-03` 及實際查詢的遠端 `main` 均為 `8d47f4afd3f7724ead08834c6ad5e4a069a65c5b`，已切換至 `dev/m2-03`。Gitleaks 8.30.1 可執行且本機 Hook 指向 `.githooks`。官方五小時視窗開始時剩餘 98%。
- 已建立 [驗收清單及風險初評](M2-03-PLAN.md)，並安排 Architect 與 Security Reviewer 進行獨立前置設計。既有工作 `completed` 僅代表 Chunk 寫回；不得由 Qdrant 成功推論版本可發布。安全掃描與發布仍依原契約處理。
- WSL 在沙箱回報存取遭拒，文件改以 UTF-8 PowerShell 讀取；Docker 在沙箱內無法連線，授權後唯讀 `docker info` 顯示服務版本 29.9.3。M2-03 整體實作尚未完成。
- Sol High 前置審查與執行紀錄見工作計畫；目前僅放行純模型規格、向量及 manifest，資料庫／外部 I/O 的具體契約尚待補齊。新增無 I/O 的 Provider 介面、fake、模型規格雜湊與清單驗證；暫存目錄安裝 pytest 後，在 `apps/api` 執行 `python -m pytest tests/test_embedding_provider.py tests/test_vector_manifest.py -q -p no:cacheprovider`：**22 passed、17 subtests passed**。獨立覆核指出來源集合、維度、來源追溯及極小數正規化缺陷，修正後 Architect 與 Security Reviewer 的相關差異複驗均 **PASS**。未執行整合或 E2E。
- WSL 以授權方式可啟動且 systemd 為 running；WSL 已有 Ollama，但未列出 BGE-M3。共用 Ollama HTTP 尚未證明符合原在途終止與可確認回收契約。Qdrant `prw` 可刪同租戶索引是記錄中的權限風險；受限 gateway 屬非阻塞強化，仍須實測 collection 隔離。
- 額度五小時剩餘 15% 時停止啟動新工作。0017 靜態 metadata 尚未提交：一次性 PostgreSQL 初版 4 passed、線上升級成功且離線／降版拒絕；安全覆核指出兩項負向測試可能被無關約束遮蔽，實作者修正後回報隔離套件 **4 passed**，但主代理尚未重跑且雙角色尚未複驗最終測試差異。SQL 初審未發現阻擋缺陷，不可據此宣稱 0017 驗收或提交。I/O 候選契約及 Qdrant 局部探針見 [契約](M2-03-IO-CONTRACT.md)與 [證據](TEST_EVIDENCE.md)。

## 2026-11-30 M2-02 Sol High 最終覆核與合併準備

- 起點 `dev/m2-02-wip` 為 `b0a54d1`，工作樹乾淨，與 GitHub 同名分支一致。GitHub `main` 為 `1a2175f`，是候選祖先，候選原先領先 95 筆，無待推送提交。GitHub 未有該來源至 `main` 的開放 PR，該遠端提交回報 0 項 Check Run。正式產品程式基準含 `01c4c79` 與 AGY 修正 `574c3e1`。
- 初評涵蓋 Migration／資料約束（+2）、多模組（+2）、在途故障證據不足（+2），共 6 分，命中安全架構、租戶授權、交易、並行及復原強制升級。主代理 `gpt-6.2-sol / high` 執行整合驗證。差異複評只修改 E2E 測試與文件，無新加分，仍由雙角色覆驗高風險驗收證據。
- Architect 核對正式 0016、鎖序、`cancel_lease`、systemd 監督、正式 Worker 及 Chunk 寫回。Security Reviewer 核對 Migration 權限閉包、租約隔離、READY 放行、原絕對截止與核心計時器、回收不明與持久封鎖。兩位對原候選均為 **CONDITIONAL PASS**，條件為補齊 P2-4 在途故障證據。依其發現加強測試，兩位對最終測試差異均為 **PASS**。正式 systemd 實測通過，原條件已滿足，兩項獨立覆核均結案。Codex `turn_context` 核對實際覆核與兩次複驗均為 `gpt-6.1-sol / high`。Architect 執行 ID 為 `01a22981-ee3a-7011-82f3-77106c4f2c83`，Security Reviewer 為 `01a22982-0742-7190-923b-c7219fb26f74`。
- P2-4 首輪 17 通過、1 失敗，失聯案例在原單元已停止並卸載後再次 stop 得到退出碼 5。依同一單元的 Journal 與後查定位。使用者核准以原 CLI 已退出、manager 無 Job、精確 cgroup 為空及持久封鎖生效為清理驗收依據，修正後完整 E2E **18 passed**。
- 使用者另核准保留真實硬截止並補回 Broker 時鐘注入。在正式 `activate()` 後只送 PDF 開頭，確認同一 Invocation 仍 active、已收到部分輸入且實際原期限未到，才由 Broker 逾期分支呼叫正式回收。核對回收成功、`failed/watchdog_timeout`、四個租約欄位清空及零 Chunk。Architect 與 Security Reviewer 僅複驗新增測試，均為 **PASS**，`turn_context` 確認每位使用 `gpt-6.1-sol / high`。先跑兩個目標案例 **2 passed、17 deselected**，再跑完整隔離 E2E **19 passed**，據此結案 P2-4。[驗收證據](TEST_EVIDENCE.md)

| AGY 項目 | 結案 | 依據 |
|---|---|---|
| P2-1 | FIXED | 啟動身分未證實時嘗試停止及等待，保留 pending。單元測試與真實錯誤啟動案例通過。 |
| P2-2 | FIXED | 回收使用受原期限約束的獨立預算。短 `wait_slice` 回歸與實際逾時案例通過。 |
| P2-3 | FIXED | BrokenPipe／ConnectionReset、輸出上限及分類單元通過。真實 Parser 的負向 PDF 與 stdout 超限均驗證失敗狀態及零 Chunk。 |
| P2-4 | FIXED | 正式 systemd 完整隔離套件通過，涵蓋負向 PDF、放行後在途撤權、原截止及 Broker 主動逾期終止、READY／activation 後 Broker 死亡、啟動失敗、管理查核失聯及輸出超限。 |
| P3-1 | FIXED | 輸出緩衝區原地清零成功，單元測試保留同一緩衝區參照驗證。 |
| P3-2a | FIXED | `_best_effort_fail()` 傳遞 `UnsafeWorkerConfiguration`，Broker 單元回歸通過。 |
| P3-2b | DEFERRED | 依已登錄範圍維持舊 `SqlIndexDatabase` 適配器與 `_supervise_download`，正式 `run_job()` 走可信部署入口。 |
| P3-3 | DEFERRED | 依已登錄範圍維持 `20.5s` 檢查與 systemd 理論停止窗差異。獨立核心期限仍受原截止約束，兩位覆核維持 P3。 |
| P3-4 | FIXED | E2E runner 的 0016 說明及訊息已校正。實跑確認升至 0016，重跑冪等，依預期拒絕降版。 |

- 無已知未結案的 P0／P1／P2，本機最終驗收 **PASS**。候選合併依既定 PR 差異、M1 CI、Key Registry 及 Gitleaks 檢查。使用者已授權門檻通過後合併並從最新 `main` 建立 `dev/m2-03`。正式部署閘門維持獨立，見 [ACCEPTANCE.md](../testing/ACCEPTANCE.md#10-m2-02-索引-worker-與-pdf-解析驗收2026-11-29)。

## 2026-11-30 移除 Gemini agent 設定

- 依使用者指示移除 Gemini Worker 的角色設定與專案分派規則；既有歷史審查與交接證據保留。
- 初評及差異複評：範圍為代理設定與文件，未命中強制升級條件，各加分項均為 0，總分 0；主代理執行並檢查差異。未變更產品執行邏輯或安全契約。
- 使用者已授權推送目前分支；M2-02 的高風險最終覆核、正式 systemd 環境驗證及合併限制仍依既有驗收紀錄處理。

## 2026-11-29 M2-02 獨立最終審查與 P2 修正

- 以 `1a7869a` 為基準執行由 `agy-architect` 與 `agy-security-reviewer`（`pro` 唯讀模型）組成的獨立最終審查，兩者均判定 **CONDITIONAL PASS**（無 P0/P1 安全或架構缺陷），並指出正式 systemd 路徑的 P2-1/P2-2/P2-3/P2-4 缺陷與測試缺口。
- 修正 [index_systemd_parser.py](../../apps/api/src/index_systemd_parser.py)：`_reap()` 於 `invocation is None` 時執行 best-effort `stop` 與 `process.wait()` 同時維持保留 `parser.pending` 與回傳 `False`（P2-1）；`wait()` 取得退出碼後改以 `min(now + 5.0, deadline)` 執行 `_reap()`（P2-2）；捕捉 `send()`/`recv()` 的 `BrokenPipeError`/`ConnectionResetError`、於 stdout 超限時設定 `failure_reason="limit"` 並安全回收（P2-3）；`discard()` 先原地清零緩衝區（P3-1）；`_reap()` 僅在 `failure_reason is None` 時寫入 `invalid_pdf`。
- 修正 [document_index_broker.py](../../apps/api/src/document_index_broker.py) `_best_effort_fail()` 不吞噬 `UnsafeWorkerConfiguration`（P3-2a），並更新 [run_index_e2e_isolated.py](../../scripts/testing/run_index_e2e_isolated.py) `0016_index_cancel_lease` 註解／訊息（P3-4）。
- 登錄技術債（依範圍限制不進行重構）：`document_index_worker.py` 保留供舊單元測試使用的 4 參數 `SqlIndexDatabase` 與 `_supervise_download`（P3-2b）；`index_systemd_parser.py` 預留 `20.5s` vs `RuntimeMaxSec=20s + TimeoutStopSec=2s` 理論停止窗差異（P3-3）。
- 新增 [test_index_systemd_parser.py](../../apps/api/tests/test_index_systemd_parser.py)（8 項單元測試），並於 [test_index_e2e_isolated.py](../../apps/api/tests/test_index_e2e_isolated.py) 補上 `user_a` `finally` 恢復及 3 項正式 systemd 路徑負向／在途撤權／跨硬截止 E2E 測試（P2-4）。
- 實測：隔離 API 容器內執行 `test_index_systemd_parser`、`test_document_index_broker`、`test_document_index_launchers`、`test_document_index_worker` 共 **65 passed, 0 skipped**；Docker 路徑 `run_index_e2e_isolated.py` **8 passed, 7 skipped**（7 項 systemd 專用測試因本機未安裝 `/var/lib/eaia-index-worker`、`/usr/local/libexec/eaia-index-parser-systemd` 與 `/usr/local/lib/eaia-index-parser/rootfs` 而略過）。
- `agy-architect` 與 `agy-security-reviewer` 對本次修正差異完成二次獨立唯讀覆驗，程式碼與測試設計本身均判定 **PASS**。待辦：1) 於目標／臨時 Linux systemd 環境實跑 `run_index_e2e_isolated.py --systemd-parser`（覆蓋新增 3 項 E2E）；2) Codex 額度恢復後補齊 `gpt-6.1-sol / high` 最終覆核。維持不 Push、不合併 `main`、不開始 M2-03。

## 2026-11-29 M2-02 本機結案與分支整合

- 起始 `dev/m2-02-wip` 為 `01c4c79` 且工作樹乾淨。向 GitHub 唯讀核對 `main` 為 `1a2175f`，遠端 `dev/m2-02-wip` 及 `docs/code-maintainability` 同為 `bd7b6bd`，未見同來源至 `main` 的開啟中 PR。`bd7b6bd` 已是功能提交祖先，既有註解已整合，無新分岔或衝突。
- 本輪只校正 Docker 與 Worker 註解、驗收文件及一處測試檔尾空白。初評與差異複評均為 0 分，無執行行為、安全契約、Migration 或公開介面變更。獨立 Architect 與 Security Reviewer 另核對既有 `main` 合併限制，確認 systemd 切片的 Sol High PASS 尚未覆蓋正式 `0016` 及 Broker 租約取消接線等高風險範圍。
- Python AST／Docker 建置指令等效檢查通過。Windows 回歸 **56 passed、1 skipped**，WSL Docker 隔離回歸 **8 passed、4 skipped**；沿用相同執行邏輯的 systemd 驗收證據。結案前掃描 `1a2175f..01c4c79` 共 92 筆提交，Gitleaks 無發現。詳細範圍見 [驗收證據](TEST_EVIDENCE.md)。
- 本機隔離結案完成。遠端推送、PR 及 `main` 整合待授權和 [驗收文件](../testing/ACCEPTANCE.md#10-m2-02-索引-worker-與-pdf-解析驗收2026-11-29) 所列條件。M2-03 暫緩至 `main` 合併完成。

## 2026-11-29 M2-02 Linux systemd 正式入口隔離驗收

- 範圍為 Parser 監督可行性決策、固定 systemd 啟動器、原絕對截止、跨 Worker 重啟的回收封鎖及可信 `run_job` 入口。使用者核准 Linux systemd 部署範圍，原安全契約照常適用。正式整合沿用 Broker 的重驗與 Writer 對帳，無新增 Migration、API 或通用 Supervisor。
- 初評與差異複評命中安全架構、授權、並行與復原強制升級。涉及至少三個模組（+2），部署及失聯語意需複核（+2），合計 4 分。主代理執行實作與驗收，Architect／Security Reviewer 前置與最終程式差異複驗均完成，最終均 PASS。兩角色核對執行紀錄均為 `gpt-6.1-sol / high`。
- 完整隔離 E2E **12 passed**，另有 Linux 核心防護 **3 passed**、Windows 相關回歸 **56 passed、1 skipped**，並核對真實 systemd 單元的隔離與資源限制。首次整合發現 systemd 255 不接受 transient `JobTimeoutSec`，及 Parser 匯入時呼叫 `socket` 被外層直接終止。分別移除不適用的設定、改為封鎖並回傳 EPERM，另外從核心停用 Parser 傾印。最終結果、故障驗收範圍及未驗證事項見 [驗收證據](TEST_EVIDENCE.md)。
- 選定的 Linux systemd 路徑完成本機隔離驗收。隔離測試沒停止宿主 PID 1，正式部署、發布及 Cleaner DELETE 各自依契約處理。

- 正式 MinIO 啟動授權已接入現有 Broker。Linux 固定子程序以空環境及單次私有 socket 啟動，READY 後以原租約與 permit 的受控 DB 交易重驗；憑證只傳一次，未確認不重送，父子共同採同一原硬截止。初評及差異複評命中安全架構、租戶授權、並行與復原強制升級，跨 Broker、Launcher、子程序與測試 +2，未改 Migration 或外部 API。規範與正負測試證據見 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)。

- 2026-11-28 接續 GitHub `700d641` 並讀取新版規範。隔離 E2E 選擇工具 `6e26359` 驗證通過，包含指定、零匹配與預設完整模式；精確差異已執行正常 Hook 與 Gitleaks。詳見 [驗收證據索引](TEST_EVIDENCE.md)。範圍僅測試 CLI，未改安全架構、交易、相依服務或公開 API，初評及差異重評 0 分。
- 正式受控 MinIO 路徑重現 SIGKILL 後共享鎖仍被持有，影響硬截止後的清理確認。以單一子程序寫入的 RawValue 及退出證據修正，未知 handle 由本程序登錄保留。初評／差異重評命中安全架構、並行及復原強制升級，未改公開 API、Migration 或授權範圍。架構與資安角色執行 `gpt-6.1-sol / high` 前置審查及限定複驗。新增、受影響測試與未涵蓋範圍見 [驗收證據](TEST_EVIDENCE.md)。尚未完成獨立監督、MinIO 啟動資料閘門或正式 Worker 入口。

## 2026-11-28 M2-02 原始驗收範圍核對

- 依原目標補做真實 Docker 清理案例。一次性 E2E runner 先由獨立測試 supervisor 同步 pending，再送出唯一 create。測試觀察本次容器已為 `created`，即終止並回收 Broker。Supervisor 在收到 EOF 後消費原 CLI 的成功回覆、同步保存完整 CID，以同一 Engine、名稱、映像、nonce、未啟動及 stdin 未開啟核對歸屬。非強制移除後，測試端獨立確認完整 CID 和精確名稱均不存在。結果不明時保留原 pending 與已知 CID。
- WSL `python3 -B scripts/testing/run_index_e2e_isolated.py` 最終 **7 項通過**。初評與差異複評命中安全隔離、並行、復原及受控資料刪除強制升級，範圍僅為本次測試自行建立的 inert Docker 容器。Architect／Security Reviewer 實際使用 `gpt-6.1-sol / high`，限定複驗通過。
- 此次證明真實容器的建立回覆尚未被消費時，Broker 死亡後原 supervisor 仍可完成精確回收。已觀察到 daemon 建立成功，未模擬其永久失聯或 supervisor 自身死亡，也未接入正式 Worker。原驗收餘項依既有安全與清理結果判定。

- 以 M2-02 開始時的 README 及本分支基準 `1a2175f` 的索引授權 ADR、交接清單判定。原定交付為安全領用索引工作、隔離且受限的 PDF 解析，以及產生可追溯至頁碼與文件版本的區塊。原有安全驗收包含短期許可硬截止、強制終止與清理及最終獨立審查。
- 目前受控 Broker → Parser → 區塊寫回的隔離 E2E **6 項通過**，涵蓋跨租戶拒絕、頁數上限及所列逾時／撤權回歸。正式 Worker `run_job()` 仍拒絕執行，完整硬截止／強制清理與最終放行尚無通過紀錄，因此整體 M2-02 尚未驗收。這次是核對既有測試證據，未新增測試或重跑。
- Private user namespace 屬後續 sleep canary 的實驗設定，並非原始 M2-02 驗收的獨立條件。下方 Docker 觀察僅供該實驗參考。後續改以原有可觀察結果判定，包含未授權時的資料拒絕、硬截止及可確認的回收。

## 2026-11-28 M2-02 獨立直接子程序監督

- 原生 Docker CLI `inspect` 身分解碼切片在測試工具內新增固定合成名稱、完整 Container ID、不可變 Image ID 與 `created` 狀態核對。輸入上限 64 KiB，拒絕重複鍵、不合法 JSON 與超限結構，輸出只保留身分且 start／remove 授權永遠為 False。初評及差異複評命中安全架構、未修改正式介面或 Migration。這是純資料切片，無 Docker 呼叫，不證明 daemon 來源、隔離設定或清理歸屬。
- WSL 全合成回歸 **122 項通過**，資安角色另獨立執行新模組 **4 項通過**。現有固定容器規格仍僅涵蓋 Windows named pipe，Linux daemon 身分、namespace 與完整原生設定須另行驗證。
- 啟動本機 Docker Desktop 後 Windows 查詢回報 Docker **29.9.3／API 1.56／Linux**，WSL 恢復 Linux CLI 與 Unix socket。本切片未建立容器，也未查核任何既有專案容器。架構及資安角色限定複驗均通過，執行紀錄為 `gpt-6.1-sol / high`。
- 恢復後在 WSL 重新執行 `python3 -B scripts/testing/run_index_e2e_isolated.py`，既有一次性 PostgreSQL／MinIO／Parser 回歸 **6 項通過**。這套測試仍走現有 Watchdog，未接新獨立監督。
- 唯讀檢查 `/var/run/docker.sock` 解析至 `/run/docker.sock`，socket 為 root 擁有的 0660，SO_PEERCRED 顯示可見的 root peer。這只識別 WSL 當前連線端，未與獨立提供的可信 Engine ID 綁定。固定 API 查詢收到 HTTP 200、JSON、chunked。Docker 回報 seccomp 與 cgroup namespace，未回報 user namespace remap；目前沒有既定 canary profile 所需的 private user namespace 實證。下一輪 adapter 需處理有界 chunked、來源綁定與安全欄位差異，再進入真實 inert create 及精確回收驗證。

- 接續 `548dcdb`，在測試端加入 Linux 獨立程序監督。可信 harness 交付私有目錄 FD 與專用 socketpair。Supervisor 在開啟固定合成子程序前獨占建立 pending，依序同步檔案及目錄，然後在原單調時鐘期限內使用既有 pidfd 與單一 wait owner 回收。已有 marker、同步失敗、重複請求或連線先中斷均拒絕建立。未知清理保留 marker，不以 PID 數字發訊號或重試。
- WSL 原生 `/tmp` 執行 `python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p 'test_*.py' -q`，**118 項通過**，涵蓋檔案與目錄同步失敗、短寫、重複請求、原截止與身分未確認。真實測試先建立合成子程序、暫停 Popen 的回傳，測試程式確認該程序仍活著且 pending 已寫入，再精確終止 Broker。Supervisor 保持存續，取得遲到的回傳後完成回收，測試端以同一 pidfd 觀察退出。
- 本輪初評及差異複評命中安全架構、並行與復原強制升級，跨既有儲存、監督與測試 +2。此切片只驗直接子程序，未接正式 Broker、Docker、MinIO、PDF 或任何資料放行。Supervisor 自身死亡、Popen 永不回傳、Docker daemon 晚到建立與隔離資源對帳仍待驗。M2-02 P1 與合併限制維持。

## 2026-11-27 M2-02 真實容器啟動截止驗收

- 第三切片在 stdin 首次寫入前以原時間及同一時鐘再檢查有效性。拒絕時關閉空白 stdin、保留原始 handle 給 Watchdog 回收，即使程序回傳 0 也拒絕輸出。初評與差異複評命中安全架構、並行及復原強制升級，限定於輸入執行緒與隔離回歸。架構及資安限定複驗通過。
- Windows Launcher／Broker 單元 **36 passed**。最終 WSL 隔離 E2E **6 passed**，其中真實 Popen 在期限內送出，測試以完整 CID 及 Docker inspect 確認容器運行，注入延遲至期限後才回傳。主機端 stdin 成功寫入 0 位元組，工作收斂為逾時、資料庫 0 區塊，精確 CID 後查不存在。較早一輪此修正的晚回傳案例已通過，但既有在途撤權／逾時測試報清理未確認，最終重跑通過，原因尚未獨立確認。
- 獨立存續監督、Popen 永不回傳、晚到 create、MinIO 授權放行及 daemon 失聯仍未完成。官方五小時剩餘 13%，依規範完成本切片提交後停止新工作，維持 M2-02 整體 P1 與合併限制。

- 後續切片：唯讀 Docker context 查核以原階段剩餘預算為上限，最多 10 秒。查核的 `TimeoutExpired` 在建立身分檔及 Popen 前轉為固定拒絕，Broker 嘗試取消對應租約。初評及差異複評命中安全架構與復原，未改公開介面或 Migration。Architect 與 Security Reviewer 限定複驗通過。
- Windows Launcher／Broker 單元測試 **35 passed**。WSL 隔離 E2E **5 passed**，分別驗證 Docker 查核跨截止才成功回覆及成功查核後注入 `TimeoutExpired`，均零容器啟動、零區塊且租約收斂。本輪未令實際 daemon 卡住，也未涵蓋 `Popen` 本身阻塞。

- 限定修正已通過。Broker 與 Parser 啟動器共用單調時鐘域；Parser 在入口、Docker 查核返回後與送出建立請求前核對原期限。確認尚未建立程序時，以完整租約嘗試取消。初評與差異複評均命中安全架構、並行與復原強制升級，跨 Broker／Launcher／驗收測試 +2。Architect 與 Security Reviewer 對此切片限定複驗通過。
- 同一故障注入改驗零 Docker 啟動、零 PDF、租約工作為 `failed/watchdog_timeout`、零區塊及無 Parser 殘留。WSL 隔離 E2E **4 passed**，Windows Broker／Launcher／Worker 單元 **50 passed**。Windows 誤以 wildcard 收集 PostgreSQL 模組時缺少 pytest，以指定三個 unittest 模組重跑通過。
- 本切片只封住 Docker 查核成功返回但期限已過的窗口；尚未處理 Popen 阻塞、晚到建立、MinIO 啟動資料閘門、獨立監督者存續及 daemon 失聯。整體 P1 與合併限制維持。既有四個未追蹤檔已移至 Git 忽略的 `test-results/local-m2-02-20261127/`，保留原相對路徑與 SHA-256 清單。

- P1 影響 Parser 啟動至 Watchdog 接手的期間。退出條件為實際啟動查核跨過截止時，容器未收到 PDF、資料庫未寫入區塊，且隔離資源清理可確認。本輪僅用一次性 PostgreSQL、MinIO、無網路 Parser 與合成 PDF。依工作規範先由 Architect 與 Security Reviewer 唯讀確認故障注入範圍，未修改執行流程。
- WSL 執行 `python3 -B scripts/testing/run_index_e2e_isolated.py`。首輪新案例受共用測試帳號已停權影響，未抵達目標窗口。調整案例順序，在全新隔離環境重跑，結果 **3 passed、1 failed**，exit 1。
- 注入只延後真實 Docker context 查核的回覆至硬截止後，測試在 Launcher 返回前有界等待真實 Parser 回覆。容器輸出命中合成 PDF 標記，證明在此排程下截止後仍可讀入 PDF。Broker 隨後拋出 TimeoutError，該文件版本寫入 0 個區塊，既有隔離環境的 Parser 殘留查核通過。
- 本輪重現結果只涵蓋 Parser 啟動查核跨截止。尚未驗證啟動中的 MinIO 存取、晚到 create 與 daemon 查詢／移除失敗。P1 未修復，驗收未通過，維持禁止合併。保留未提交的回歸測試供後續修正以同一窗口重驗。

## 2026-11-27 M2-02 啟動監督前置查核

- 第二切片採用合成 PostgreSQL intent fence 作為單一狀態權威的原型。初評與差異複評皆命中交易、鎖定、並行及復原強制升級，測試 fixture 新增資料約束 +2，未修改正式 Migration 或公開契約。架構及資安前置設計與差異複驗均核對為 `gpt-6.1-sol / high`。
- `python -B scripts/testing/run_synthetic_supervisor_fence.py` 在 Docker 29.9.3 一次性 PostgreSQL 取得 7 passed。實測兩種 begin／restart 順序及同版本 begin，均核對實際 blocker PID、commit／rollback 與最終狀態。另開連線觀察結果的案例只模擬呼叫者未取得回覆，未注入實際連線中斷。
- 合成 fixture 只有一個固定 scope，舊 epoch、舊版本與不同 intent 無法增寫，unknown 無復活入口。此原型未進 Alembic，沒有下載、解析或啟動授權。PostgreSQL 使用 tmpfs，測試不證明實體重啟耐久或快照防回滾。正式方案下一段須建立可信 bootstrap 與備份還原後的隔離及對帳契約，再接獨立 supervisor 與惰性資料閘門。

- 本輪初評：範圍為啟動監督、持久 intent 與資料釋出閘門；命中安全架構、並行與復原強制升級，跨模組 +2、規格尚待細化 +2，共 4 分。先進行 Architect 與 Security Reviewer 唯讀前置設計，實作及最終差異仍須依規範核對角色實際模型與推理強度後完成獨立複驗。
- 前置建議：先處理 Linux 私有儲存的單寫入者、原子狀態及保守重啟分類，再分別實作存續 supervisor、惰性下載與 Parser 資料閘門。啟用後 supervisor 中斷時，Parser 容器尚缺經驗證的自主停止期限；持久化防回滾、可信 bootstrap、儲存路徑、時鐘域及秘密交付仍須在實作前確立。現有記憶體 ledger、checkpoint codec 與合成 gate 均不能作為已完成的持久監督證據。
- 已從 Codex rollout 的 `turn_context` 核對 Architect（`01a21d77-dcda-7812-af86-274a2e05cbd8`）與 Security Reviewer（`01a21d77-eb7d-7fb0-8f73-f21218919fee`）的前置設計及複驗使用 `gpt-6.1-sol / high`。
- 完成合成一次性 checkpoint 儲存切片，實作位於 `scripts/testing/pdf_sandbox/cleanup_checkpoint_store.py`。已開啟的可信 Linux 私有目錄用獨立檔案描述取得排他鎖，以固定名稱獨占建立 pending，再依序同步檔案、改名、同步目錄。殘留 pending 阻擋寫入及讀取，有效紀錄也只產生不含操作授權的重啟觀察。目錄同步失敗後仍可讀到紀錄時，僅表示觀察當下可讀。差異複評仍命中安全架構、並行與復原強制升級，範圍限合成儲存及測試。
- 在 WSL Ubuntu 原生 `/tmp` 執行 `PYTHONPATH=scripts/testing/pdf_sandbox python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p 'test_cleanup_checkpoint*.py' -q`，共 26 項通過。案例含同程序／跨程序鎖、短寫／短讀、同步與改名失敗、殘留、非一般檔案、過寬權限、硬連結與有界解碼。
- Architect 與 Security Reviewer 均同意限定保存合成一次性儲存切片。兩者以唯讀方式複驗，Linux 測試由主代理執行。
- 下一切片仍須建立可信目錄初始化、部署儲存與防回滾策略，以及可跨 Broker 中斷的 supervisor。一次性紀錄未提供跨版本 CAS、正式路徑／ACL 查核或舊狀態防回滾。尚未接入 MinIO 或 Parser，未重跑容器整合測試。P1 與合併限制仍維持。

> 以下保留當時的里程碑及接續工作紀錄。現況與下一階段入口見 [CURRENT_STATE.md](CURRENT_STATE.md)。

| 階段 | 狀態 | 證據 |
|---|---|---|
| M1-01 環境驗證 | 本機已完成 | [驗證紀錄](M1-01-VERIFICATION.md) |
| 本機 Git 機密防護 | 本機已完成 | 2026-11-12 隔離 Repository 提交測試 6 項通過；安全修正 `141ffae9f35f91ecde0e16060ac10d9447d186f0` |
| M1-02 身分驗證與租戶管理 | 本機功能完成，整合驗收待 M1-05 | 密碼雜湊、JWT、Session、首次建帳、受控新租戶、成員管理及全域停權已有測試；空白資料庫初始化案例在既有資料庫跳過 |
| M1-03 RBAC 與租戶隔離 | 本機基礎完成，ERP 執行點待 M3 | Tenant Context、Role Policy、倉庫 Scope 與跨租戶測試已實作；實際 ERP 倉庫歸屬仍需 M3 複驗 |
| M1-04 React 登入與管理介面 | 本機 Headless 瀏覽器驗收通過，仍有間歇性 API 風險 | Playwright Test 驗證登入、錯誤密碼、租戶切換、跨租戶拒絕與登出；一次登出回 500 後未再重現 |
| M1-05 CI 與整合驗收 | Accepted with Known Issues（有條件驗收通過） | `66aabc9` 的 Python、dotnet、frontend、compose、e2e 與 Gitleaks 工作成功；本次隔離 E2E 4 passed；單次登出 500 留存[獨立追蹤](issues/LOGOUT-500.md) |
| M2 RAG | M2-01 與 M2-02 核心已實作並通過隔離驗證；M2-03 向量索引、檢索、問答及 Cleaner `DELETE` 待完成 | `0006`–`0012`（上傳／ACL／鍵登錄）與 `0013`–`0015`（授權世代／入隊授權／雙角色索引消費）；隔離 PostgreSQL + MinIO + `--network=none` Parser 容器 E2E 與 M1/M2-01 回歸通過（`agy` `pro` 唯讀替代審查）；`run_job()` 持續停用，Cleaner `DELETE` 維持封鎖 |

## 下一個任務

1. M2 主線進入 PDF Parsing（PDF 解析）、Chunking（區塊切分）與 Embedding（向量嵌入）。先驗證合成 PDF 的隔離與資源限制，再建立只接受已儲存、有效世代且同租戶的索引工作消費入口。發布與檢索待各自驗收。
2. Cleaner 開發停在 `waiting_fence`。寫入排空、正式租戶隔離、故障還原與刪除授權仍未驗證。

> 2026-11-13 [儲存安全性實證](../testing/M2-01-STORAGE-SAFETY-PROOF.md)完成，獨立安全審查為 **CONDITIONAL PASS**。已實測晚到 PUT 在 DELETE 後重建舊鍵，新世代的獨立鍵未受影響。可靠寫入排空及部署安全條件仍待驗，正式 Cleaner DELETE 維持封鎖。

> 2026-11-13 第三切片安全設計：新增 [清理設計與待執行測試矩陣](../architecture/M2-01-CLEANUP-DESIGN.md)。獨立安全審查為 **CONDITIONAL PASS**；舊 PUT 排空、故障還原與資料面隔離仍有 High 未驗證，**不得開始正式刪除實作**。

> 2026-11-13 獨立複驗：第二切片唯讀範圍為 **CONDITIONAL PASS**；第三切片高風險刪除實作仍受阻，詳見 [獨立驗證報告](INDEPENDENT-REVIEW-M2-01.md)。下方既有工作清單與 agy 歷史測試記錄不代表解除此限制。

RAG-T01 仍待驗收。歷史瀏覽器登出 500 依[追蹤紀錄](issues/LOGOUT-500.md)保留。

## 2026-11-27 清理修正提交後的真實容器與隔離回歸驗證

- 範圍：只執行既有測試，不修改程式、Migration 或測試；對象為已提交的 `21da1b3`（額度政策與進度文件）與 `38d7b0b`（Watchdog 清理期限、overflow 回收、續期許可傳遞）。未命中新的強制升級條件，加分 0；本環境（Antigravity CLI）無法核對 `gpt-6.1-sol / high` 執行事件，`38d7b0b` 的最終差異雙角色複驗仍以先前限定 PASS 為限，不視為整體放行。
- 使用者明確確認解除「無法確認五小時額度時最多兩項小任務就停止」的限制，僅本次對話有效；仍在速率限制、安全風險或三次修復失敗時停止。
- M1 瀏覽器 E2E（本機 Docker Compose + Playwright）：安裝 `chromium-headless-shell` 後執行 `python3 -B scripts/testing/run_m1_e2e.py` → **5 passed (4.0s)**，無殘留容器；同步更新 [M2-02-HANDOFF.md](M2-02-HANDOFF.md) 對齊目前實作與審查狀態。
- Claude Opus 5.5 子代理因第三方額度耗盡（`RESOURCE_EXHAUSTED 429`）無法啟動，依使用者指示改用 Gemini `pro` 唯讀替代子代理（`agy-architect`、`agy-security-reviewer`）接續 `0016` 租約取消前置設計（結果標記待 Sol High 最終覆核，不解除 Worker／Cleaner DELETE／`0016` 正式套用限制）。
- **切片一（完整 `0016` 草稿補強與隔離實測，未正式化）**：
  - 依雙角色前置設計拍板：舊 `cancel_job` 採方案 A（撤銷 `agent_index_broker` 執行權，輪替後等租約逾期由 `claim()` 回收）；允許尚未被重領的過期租約由原持有者以 `cancel_lease` 收斂；已停用 `NOLOGIN` 歷史服務登入須先 `REVOKE`；`0016` 禁用 `offline_mode`。
  - 補強 [0016_index_cancel_lease.sql.draft](drafts/m2-02/0016_index_cancel_lease.sql.draft)（保留固定阻擋與 `DEFAULT_ACL_COMPONENT_BEGIN/END`）及 [0016_index_cancel_lease.py.draft](drafts/m2-02/0016_index_cancel_lease.py.draft)，涵蓋遞移角色閉包、禁止轉授、核心 `NOLOGIN` 禁互授、全物件 ACL／RLS／Trigger／約束／15 函式指紋白名單、鎖前 `NULL`/`sc.binding_id` 短路與不可變 `accepted` 核對。
  - 實測：`run_index_default_acl_component_isolated.py` **6 passed (0.30s)**；`run_index_grant_isolated.py --fenced` 第一輪隔離測試 **26 passed, 39 deselected (5.50s)**，第二輪於獨立庫走通 `0015 -> ! upgrade head --sql -> upgrade head (0016) -> upgrade head (冪等) -> ! downgrade -1`。
  - `agy-architect` 與 `agy-security-reviewer`（`pro` 唯讀替代審查）均給予切片一限定 **PASS**（待 Sol High 最終覆核；尚餘 `0016` 多 grantor P3 註記於正式化前順手補齊；未正式放行 `0016`）。
- 單元測試（WSL）：Launcher／Broker／Worker 三模組 **48 tests OK（skipped=2，SQLAlchemy 容器內測）**。
- 真實容器隔離 E2E（本機 Docker 29.9.3，非沙箱）：`python3 -B scripts/testing/run_index_e2e_isolated.py` 經 `alembic upgrade head` 至 `0015_index_auth_consume` 後 **3 passed**（成功寫回與日誌脫敏、負向 PDF／跨租戶拒絕、在途撤權與硬截止強殺真實容器）。這是先前清理切片「尚未進行真實容器 E2E」的回歸證據，但仍未覆蓋 daemon 查詢／移除失敗、啟動中逾期或晚到 create 等故障注入窗口。
- 隔離授權回歸：`--consume` **38 passed, 6 deselected** + **1 passed, 43 deselected**（排除未提交的 `fenced_cancel`）；預設 grant **44 passed, 1 deselected** + **1 passed, 44 deselected**；`--epoch` **26 passed**；`run_key_registry.py` **51 passed**（9 + 9 + 10 + 1 + 22）。
- 未執行：`--fenced`（依賴固定拒絕的 `0016` 草稿，不得移除阻擋）、M1 Playwright 瀏覽器 E2E、Gemini Worker 隔離驗證。執行後按名稱檢查，本次 E2E 映像與容器無殘留；另見先前遺留的 `codex-m2-pdf-parser-test:latest` 映像，非本次產生，未刪除。
- 啟動窗口 P1、`0016` 租約取消、Worker 與 Cleaner DELETE 仍未放行；未 Push。

- **切片二（Python Broker `cancel_lease` 接線與單元測試，純模擬範圍）**：
  - 修改 [document_index_broker.py](../../apps/api/src/document_index_broker.py)：`SqlBrokerDatabase` 移除 `cancel_job` 並新增 `cancel_lease(job_id, token, generation, binding_id, reason="cancelled")`；`_best_effort_cancel` 強制收受 `BrokerLease` 且 `except UnsafeWorkerConfiguration: raise` 不吞噬引擎脫敏漂移；更新全檔 10 處呼叫點；`_renew_bounded` 逾時後不併發碰同 `broker_db` `Session`。
  - 同步更新 [test_document_index_broker.py](../../apps/api/tests/test_document_index_broker.py) 與 [test_document_index_launchers.py](../../apps/api/tests/test_document_index_launchers.py) 並補測介面隔離、漂移不吞噬與逾時 Session 隔離；三模組單元測試 **Ran 48 tests - OK (skipped=2)**。
  - `agy-architect` 與 `agy-security-reviewer`（`pro` 唯讀替代審查）均給予切片二限定 **PASS**（待 Sol High 最終覆核；真實 DB 與 E2E 串接待切片三正式化 `0016` 後驗證）。

- **切片三（正式化 `0016_index_cancel_lease` Migration 與 Postgres 整合測試，`f24bd89`）**：
  - 正式新增 [0016_index_cancel_lease.py](../../apps/api/migrations/versions/0016_index_cancel_lease.py) 與 [0016_index_cancel_lease.sql](../../apps/api/migrations/versions/0016_index_cancel_lease.sql)（補齊 PG16 多 grantor 防護），並對齊 [test_index_auth_consume_postgres.py](../../apps/api/tests/test_index_auth_consume_postgres.py)（含新增真實 Postgres 下舊 Watchdog 呼叫 `SqlBrokerDatabase.cancel_lease` 不影響新持有者完成 `finish()`）與 [run_index_grant_isolated.py](../../scripts/testing/run_index_grant_isolated.py)。
  - 實測：`run_index_default_acl_component_isolated.py` **6 passed (0.23s)**；`--fenced` **29 passed, 37 deselected (10.45s)** + 真實 `alembic upgrade 0015 -> ! --sql -> 0016 -> 冪等 -> ! downgrade -1`；`--consume` **36+1 passed**；預設 grant **44+1 passed**；`--epoch` **26 passed**。`agy-architect` 與 `agy-security-reviewer`（`pro` 唯讀替代審查）均給予切片三限定 **PASS**（待 Sol High 最終覆核）。
- **切片四（`0016 head` 真實容器 E2E、全回歸與文件同步）**：
  - 更新 [test_index_e2e_isolated.py](../../apps/api/tests/test_index_e2e_isolated.py)（斷言 `0016_index_cancel_lease`、`cancel_job` 對 `agent_index_broker` 遭拒、`cancel_lease` 可用）與 [run_index_e2e_isolated.py](../../scripts/testing/run_index_e2e_isolated.py)，同步更新 [ADR-M2-02-INDEX-AUTHORIZATION.md](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md)、[SCHEMA.md](../database/SCHEMA.md) 與 [M2-02-HANDOFF.md](M2-02-HANDOFF.md)。
  - 實測：`python3 -B scripts/testing/run_index_e2e_isolated.py` → **3 passed in 4.58s**（`0001 -> 0016` 升級、MinIO 唯讀抓取、`--network=none` 容器、`terse` 日誌脫敏與真實容器超時／撤權強殺經 `cancel_lease` 收斂）；`run_key_registry.py` **51 passed**（9+9+10+1+22）；`0016 head` M1/M2-01 回歸 **38 passed, 25 skipped, 1 deselected**。
  - 仍未解除項目：真實啟動監督窗口（P1）、daemon 查詢／移除失敗與啟動中逾期／晚到 create 故障注入測試、`run_job()` 持續停用、Cleaner `DELETE` 持續封鎖；合併／部署前仍待 `gpt-6.1-sol / high` 最終覆核；未 Push。

## 2026-11-27 M2-02 合成 gate 複審修正（進行中）

- 五小時額度初查剩餘 100%。先修復上輪合成 gate 審查的 READY 目標窗口可達性、HTTP handler 回收與 SCM_RIGHTS 檔案描述符處理；命中隔離安全／並行／復原強制升級，Migration／約束 0、跨至少三模組 0、重現／規格證據已知 0，合計 0 分。沿用 2026-11-26 已核對 Sol High Architect／Security Reviewer 執行事件的前置審查；修正後必須重跑並由兩角色獨立複驗。
- 測試只限 WSL 合成資料與 loopback，不接正式 MinIO／Parser、不使用真實憑證。原 8 項 PASS 不足以證明先前缺失的 READY 可達性或 handler 清理；實驗仍在未追蹤檔案，正式啟動 P1、`0016` 與 Worker 放行皆未解除。
- 取得合成 READY 與 SCM_RIGHTS FD 殘留的有效 RED 後，修正 child 並將測試 server 改為同步、有界回收；新增已排入 activation 後 EOF 不代表撤權等測試。主代理與 tester 分別在 WSL **10 tests OK**；Architect 與 Security Reviewer 對原缺口的限定複驗 PASS（兩角色 WSL 受限，未自行取得 Linux 實測）。3 個實驗／測試／說明檔經暫存差異、Gitleaks 及 Hook 後提交 `fa3e693`；未 Push。READY 只證明測試可達性，健康 harness、直接 child 的結果不能證明 OS 父死亡、trusted supervisor、MinIO SDK、晚到 Docker create 或正式 P1 已解除。
- 下一小任務僅針對 `0016` default ACL 判斷設計獨立隔離元件測試，保留草稿固定拒絕、不使用正式資料庫；命中授權、交易及 migration 強制升級，Migration／約束 +2、跨至少三模組 0、規格／環境待明 +2，初評 4 分。已指派先前執行事件可核對為 `gpt-6.1-sol / high` 的兩角色進行前置設計；取得結果前不執行該草稿或移除阻擋。
- 前置設計及 runner／測試複審後，外層強殺 timeout 已移除以免略過內層清理，並驗證 revision 唯一。主代理在一次性本機 Docker PostgreSQL 實際以 Alembic 升級至 `0015_index_auth_consume`，只執行固定標記與 SHA-256 核對的 default ACL predicate：**6 passed**，涵蓋全域／schema 陽性、其他 owner／schema／table 陰性及獨立新連線回滾。未執行整份 `0016`，草稿 guard 原樣保留且不在正式 versions。按本輪精確名稱查詢容器、網路與映像標籤均無殘留；不代表 Docker 所有未知建立或其他資源的清理已證明。
- 完整 SQL 草稿、元件 runner 與測試三檔經兩角色限定審查同意僅作「禁止套用草稿＋元件測試」保存；暫存版逐檔 LF SHA-256 與 Architect 受審差異一致，Gitleaks 及 Hook 通過後提交 `8b9214d`，未 Push。不含 `0016` Python 草稿及其他既有變更，亦不放行完整 `0016`。
- 本輪最後官方五小時額度剩餘 **13%**，依 `AGENTS.md` 停止啟動新工作。保留現有未提交變更與 Python 草稿；完整 `0016` migration、Broker 租約取消接線與真實啟動監督仍未完成。不得啟用 Worker、Cleaner DELETE、正式套用 `0016` 或宣稱 M2-02 可放行；未 Push。
- Git 紀錄中另出現本輪主代理未建立的 `1ee6468`（保存 Gemini Worker 設定與分派限制），位於 `fa3e693` 之前；來源未核實，保留現況、不修改歷史。後續接手應先確認實際 HEAD／Status 與該提交內容。

## 2026-11-26 啟動契約純資料切片（未放行真實啟動）

- 接續 11-25 額度限制中斷的未提交差異。五小時額度初查剩餘 100%；既有 Architect／Security Reviewer 的前置設計命中安全架構、並行與復原強制條件，加分 0。兩位本輪獨立複審的啟動事件確認為 `gpt-6.1-sol / high`。
- 擴充既有純記憶體 ledger 的合成 activation 投影與一次性狀態檢查；不提供 Docker／MinIO 操作能力，所有實際操作授權為 False。舊 checkpoint 對 activation 與遭竄改的操作旗標拒絕編碼。詳見 [ledger 契約](M2-02-LEDGER-CONTRACT.md)。
- 雙角色初審指出舊 checkpoint 漏驗新旗標，以及 activation 未啟用或錯序時期限檢查可能先改變狀態；均先取得 RED 再修正，Architect 與 Security Reviewer 限定複驗 PASS。新增表格測試涵蓋可達狀態、版本優先與截止邊界。
- 主代理 Windows 三模組 **48 tests OK**；ledger／checkpoint 初步 **37 tests OK**，修正後 WSL 七組合成清理測試 **88 tests OK**（輸出 `probe not executed`，未執行真實儲存探針）。Windows 擴大測試曾因缺少 Linux `resource`／`fcntl` 產生 2 個匯入錯誤；WSL 第一次因未設定 `PYTHONPATH` 產生 2 個匯入錯誤，補上後成功。Docker／MinIO 真實端到端與新 `0016` 測試未執行。
- 此切片不證明真實 activation gate、啟動期間的晚到 create／Popen、外部 supervisor、持久化或整組容器清理；啟動窗口 P1、租約取消 fence 與正式環境放行仍未完成。
- 純資料 ledger／checkpoint、對應測試與契約共 5 檔，經暫存差異檢查、Gitleaks 及提交 Hook 通過後提交 `6b5789c`；未 Push。其他既有程式、測試、規範與交接變更未包含於此提交。
- 下一小任務為真實 Parser／MinIO 啟動窗口的前置設計，命中安全架構、並行與復原強制升級；Migration／約束 0、跨至少三模組待實作確認 0、規格／隔離機制未明 +2，設計範圍 2 分。沿用已確認 `gpt-6.1-sol / high` 的 Architect 與 Security Reviewer 分別設計並複審，修正啟用後機密通道、在途 create、supervisor 中斷與 unknown 結案語意後限定 PASS。提案見 [啟動監督設計](M2-02-STARTUP-SUPERVISION.md)，僅設計、不解除 P1；文件經暫存掃描與 Hook 後提交 `a640202`，未 Push。
- 後續候選為獨立合成 MinIO gate 實驗的前置設計：不接正式 launcher、不使用真實憑證或資料；命中隔離安全、並行與復原強制條件，Migration／約束 0、跨模組 0、規格／執行邊界未明 +2，合計 2 分。Architect／Security Reviewer 已指派唯讀前置設計；取得結果前不啟動子程序或本機服務。
- 雙角色前置設計已完成：Linux／WSL 的合成 child 使用私有 `SOCK_SEQPACKET` 與同時鐘域絕對期限；activation 前不取得本機 HTTP fixture port，合法 activation 後只對固定 loopback 路徑送一次合成 GET。封包截斷／ancillary／錯身分／期限／EOF 一律拒絕；由獨立測試父程序查請求計數及 child reap。只證明健康測試父程序下的合成情境，不證明正式 MinIO SDK、外部 supervisor、晚到 Docker create 或跨時鐘域安全，不解除啟動 P1。tester 先取得缺 helper 的 RED，實作與其餘負向測試進行中。
- 本機 WSL 對合成 gate 測試 **8 tests OK**；初步架構複審指出負向測試尚未證明 child 已到達 gate 窗口，且 HTTP handler 收尾仍需強化，不能把此結果視為切片驗收。安全複審另指出不得把 EOF 當成能撤銷已入列 activation，以及收到的 SCM_RIGHTS 應明確關閉的資源管理問題。實驗 source／tests 仍為未追蹤草稿，未提交；真實 P1 未解除。
- 雙角色最終限定複審：Architect 為 REQUEST CHANGES，須增加只證明測試可達性的合成 READY、驗完整固定請求並確實回收 handler；Security Reviewer 指出須明確關閉收到的 SCM_RIGHTS FD，並分別驗證 handler／socket 的有界回收。EOF 測試不是父程序死亡證據，已入列 activation 也不因 sender 關閉就必然撤銷。額度恢復後先補負向測試與修正，再交兩角色重驗；本輪未進一步執行或修改該實驗。
- 五小時額度最後查詢剩餘 **11%**，依停止政策不啟動新工作；先前已啟動的限定複審與交接完成後停止。未 Push、未啟用 Worker 或 Cleaner DELETE；既有未提交工作均保留。

## 2026-11-25 租約取消草稿續作（進行中）

- 初評範圍為 `0016` 租約取消草稿與隔離 PostgreSQL 測試，命中授權、交易／鎖、並行及復原強制升級；Migration／約束 +2、影響至少三模組 +2、既有故障已有靜態證據 0，合計 4 分。沿用 2026-11-24 已核對實際 `gpt-6.1-sol / high` 啟動事件的 Architect 與 Security Reviewer 前置設計；完成後須依完整差異再評分並由兩角色獨立複審。
- 五小時額度初查剩餘 99%；每週不作停止門檻。Gemini 工作樹隔離、AGY 設定繼承與逾時後程序停止仍未完成驗證，依 `AGENTS.md` 不分派專案開發；先由專案 implementer／tester 分別處理草稿與隔離測試。草稿仍不得進入正式 Alembic 路徑，亦不得用於正式資料庫。
- 獨立切片：續期後寫回仍使用舊期限，命中授權、並行與復原強制條件；Migration／約束 0、跨至少三模組 0、已重現故障 0，總分 0。沿用已核對 Sol High Architect／Security Reviewer 啟動事件的前置設計，新增 `StageResult` 傳遞交易確認的更新期限，保持 lease 總期限上限。先取得缺少新回傳契約的 RED，再以合成資料測跨原期限與總期限拒絕；完整測試和兩角色差異複驗仍待完成。
- Architect 針對期限傳遞限定複驗 PASS；Security Reviewer 以合成資料重現新增 `StageResult` 在例外 frame 保留原文參照的 P2，取得 RED 後修正結果物件清除，主代理三模組 **48 tests OK**，安全角色對此 P2 與期限傳遞限定重驗 **PASS**。此測試不證明第三方監控不會擷取其他 frame 或執行中資料。
- `0016` 草稿增加鎖前 timeout、函式 default ACL 與函式 ACL 白名單；因 schema／資料物件、約束／trigger 及現有合法服務登入角色閉包尚不完整，草稿入口刻意固定拒絕執行，不得移除阻擋或套用。安全角色指出此拒絕只對會中止交易或停止出錯的執行器有效，不保證 `psql` 預設逐語句執行會停下，禁止手動套用整份草稿。測試新增循序及有 blocker PID 的並行與 default ACL 漂移草稿，僅 AST 靜態解析，未收集或執行；固定拒絕仍存在時不得把任意失敗解讀為漂移檢查成功。
- 雙角色複核同意草稿只能隔離保存；並指出測試可能因固定阻擋而假通過。測試 helper 現在偵測草稿固定阻擋並明確失敗；仍需隔離的乾淨 `0015` baseline 及能識別 default ACL 專屬拒絕的證據，不能把其他 preflight 失敗視為成功。新增測試檔 AST 解析 OK，資料庫測試仍未執行。
- 啟動窗口安全前置設計：Architect 與 Security Reviewer 建議先擴充既有純記憶體 ledger，模擬 prepare／身分核對／授權與 activation eligibility；命中安全架構、並行及復原強制條件，加分 0，合計 0 分。兩角色實際啟動事件均為 `gpt-6.1-sol / high`。此切片不接真實 launcher、不得傳 PDF 或執行 GET，實際啟動授權固定 false；late create、supervisor、持久化及整組清理仍未證明，完成後不得解除 P1。

## 2026-11-24 額度停止政策修正

- 依使用者要求，將 `AGENTS.md` 與 [自主開發循環](AUTONOMOUS_LOOP.md)的停止門檻明確改為只看官方五小時視窗：剩餘 ≤15% 停止啟動新工作；每週剩餘額度不作為停止門檻。速率限制、額外付費及無法確認五小時額度時的停止條件維持不變。
- 下方歷史停止紀錄保留當時採用的規範與實際決策，不代表目前每週門檻仍適用。
- 本輪依新規範續作：五小時視窗剩餘 99%。清理 overflow starvation 命中並行與隔離安全強制升級；Migration／約束 0 分、跨模組 0 分、已重現故障 0 分，總分 0，仍須 Architect 與 Security Reviewer 前置設計及修正後複驗。兩角色實際啟動事件確認為 `gpt-6.1-sol / high`。
- 先建立「超限後 CLI 阻塞」回歸並取得 RED，再在 `wait()` 入口優先檢查 overflow；補充等待途中發生 overflow 且下輪應優先回收的模擬案例。Windows Python 三模組 **46 tests OK**；Architect 與 Security Reviewer 均對 starvation 修正限定複驗 **PASS**。真實容器驗證、啟動窗口、租約取消及續期寫回仍待完成，尚不能放行。
- `0016` 草稿前置設計複核結果為 REQUEST CHANGES：取消核心的鎖序與租約身分比對方向可行，但正式化前須補建立者 default ACL、函式完整 ACL、schema／表／欄與 trigger／約束、既有合法服務登入的雙向角色閉包，以及 advisory lock 前的有界 timeout；另須實測真正 Alembic 升級、漂移回滾與可辨識 blocker 的並行競態。維護窗口必須在資料庫外阻止新連線與權限變動。舊 `cancel_job` 契約測試與 Broker 呼叫也須同步調整；草稿仍保持隔離。

## 2026-11-24 M2-02 最終審查與清理修正（進行中）

- 基準 `1a2175f` 至 `b3ba00d`。Architect 與 Security Reviewer 的子代理啟動事件均顯示 `gpt-6.1-sol / high`；結論為 REQUEST CHANGES。原 `agy` `pro` 審查 PASS 不等於本輪放行。
- 發現舊租約取消可影響新租約、Parser 清理未知可能被當成功、啟動窗口未受硬截止監督、續期後寫回仍採舊期限；清理與續期問題經純模擬重現，舊租約取消及啟動窗口為靜態分析。Worker 與 Cleaner DELETE 持續停用。
- 初評命中安全架構、交易、並行及復原強制條件；擬變更 Migration／約束 +2，跨模組 +2，共 4 分。Architect 與 Security Reviewer 已完成前置設計，清理切片正在修正及獨立複審；全部問題均尚未驗收。
- 清理回歸先取得 RED：daemon 查詢失敗時原實作未拒絕。初步修訂後，安全複審指出清理重入、臨時目錄自動刪除及總截止缺口；後續新增識別檔、清理預算與模擬測試，主代理重跑 Windows Python 三模組 **41 tests OK**。Sol High 安全角色限定清理差異複審未見新增 P1／P2 成功繞過，結論為限定通過且仍需真實容器驗證；啟動窗口與其他阻擋未解除。尚未進行真實容器 E2E，不能依本次測試放行。
- 原始實作紀錄：Broker／Watchdog `4ea29e0`、Parser 啟動器 `a7de3ed`；文件記載當時採 `agy` `pro` 雙角色唯讀審查，未能僅依文件確認各段程式的實際作者。
- 租約取消 `0016` 僅保存在 [drafts/m2-02](drafts/m2-02/) 且副檔名為 `.draft`，不會被 Alembic 自動載入。隔離 PostgreSQL 在暫時提供 SQL 初稿時，fenced 專項 **1 passed、39 deselected**；這不是 Alembic `upgrade head` 測試，完整角色閉包、物件 ACL、漂移及鎖等待競態仍未完成。`--fenced` 測試目前需要在隔離複本提供 SQL，不可對正式資料庫執行。
- `agy` 與本次審查差異、可確認的測試缺口、未知的漏判原因及下次負向測試要求，見 [審查比較紀錄](M2-02-REVIEW-COMPARISON-20261124.md)。
- 最新 Architect 限定複審另指出：`wait()` 正常退出時的 daemon 清理仍另開固定預算，未受原階段硬截止約束；既有失敗分支與外層例外處理也可能重複回收，造成總回收時間超過單次 `reap_timeout`。這些監督期限缺口仍待修正；安全角色對清理結果拒絕機制的限定通過不代表整條 Watchdog 硬截止通過。
- Architect 後續建議以 `wait` 的絕對期限貫穿清理查詢、使正常等待不超過下次授權重驗或階段截止，並避免同一 handle 重複領取回收預算；詳見下一項的實作與複審狀態。
- 後續新增兩項期限回歸，先取得 **2 項 RED**；再修改等待期限傳遞與 Watchdog 回收嘗試，主代理重跑三模組 **43 tests OK**。最新差異仍待 Architect 與 Security Reviewer 獨立複審；不表示啟動窗口、租約取消或續期問題已解除。
- 雙角色複審指出 overflow 分支仍可能在等待期限已耗盡後自行取得兩秒回收預算；補上 `wait(0)` 的 RED 後，已修改為使用剩餘期限，並加入 handle 單次回收狀態。主代理重跑三模組 **44 tests OK**；最新差異待兩角色限定重驗及真實容器驗證，清理切片仍不得視為完成。
- 最後限定重驗：Architect 對 overflow 期限與單次回收差異 PASS；Security Reviewer 以純記憶體模擬發現新阻擋：overflow 已觸發、CLI 持續阻塞時，`wait()` 可能先耗盡每次預算而一直不回收，直到階段硬截止。尚未修正；需在 wait 入口先檢查 overflow，補跨兩次 wait 的回歸並交雙角色重驗。
- 官方 Codex 額度最後查詢五小時剩餘 24%、每週剩餘 15%；依停止政策不啟動新工作。此次程式、測試、草稿與文件均未提交，既有使用者變更保留；Worker 與 Cleaner DELETE 不放行。
- `0016` 草稿的安全複審仍為 REQUEST CHANGES：新函式預設 ACL／完整 ACL 白名單、schema 與資料物件 owner／權限、保護 trigger、角色閉包及鎖等待競態等仍須驗證；單一隔離測試通過不能放行。

## 2026-11-23 Gemini Worker 最小整合

- 新增 `gemini-worker` 角色與 `scripts/gemini_worker.py`。Windows Codex 使用既有 Ubuntu WSL2 的 AGY 1.5.15，呼叫模型限 Gemini 4 Hydrogen，預設 Medium。Bridge 只接受乾淨的獨立 detached 工作樹，並回傳基準、差異及 AGY 的測試自述，由主代理審查及複驗。
- 本機已驗證 Hydrogen Headless JSON、Windows 與 WSL 路徑往返、受管理工作樹的新檔差異、五種錯誤格式及合成 Python 編輯與測試。主代理獨立重跑合成測試通過（1 項及 3 項）；一次 WSL 工作區外合成寫入遭拒。
- 初評及差異重評命中安全架構強制升級，規格／環境不確定加 2 分。獨立安全角色結果為有條件通過，僅適用合成驗證。實際工作樹共享 Git 資料與原 checkout 的隔離、AGY 設定繼承及逾時後程序停止仍待驗證，依 AGENTS.md 保持自動分派停用。逾時一律標記程序狀態未知並禁止整合。原整合輪未提交。2026-11-27 已將角色設定與分派限制提交於 `1ee6468`，TOML 解析、暫存差異檢查及 Gitleaks Hook 通過。Bridge 仍待隔離驗證並留在工作區。

## 2026-11-23 M2-02 啟動器、隔離 E2E 與正式 Migration（`0013`–`0015`）完成

- **切片一（提交 `a7de3ed`）：可信無網路 Parser 容器與 MinIO 受監督下載啟動器**
  - 新增 [document_index_launchers.py](../../apps/api/src/document_index_launchers.py)（`MinioFetchHandle` + `DockerParserHandle`）、[test_document_index_launchers.py](../../apps/api/tests/test_document_index_launchers.py)、[run_index_e2e_isolated.py](../../scripts/testing/run_index_e2e_isolated.py) 與 [test_index_e2e_isolated.py](../../apps/api/tests/test_index_e2e_isolated.py)，並於 [document_index_broker.py](../../apps/api/src/document_index_broker.py) 新增 `WorkerStageProcessError` 以收斂容器確定性拒絕。
  - 依 `agy-architect` 初審修正後通過雙角色 `pro` 強制唯讀複驗 **PASS**。
- **切片二：正式化前向 Migration（`0013`–`0015`）、全套回歸與文件同步**
  - 新增正式 Alembic 前向 Migration：`0013_index_auth_epoch`（`down_revision = "0012_upload_recovery"`）→ `0014_index_auth_grant` → `0015_index_auth_consume`（保留原草稿嚴格 Preflight/Postflight、SHA-256 指紋與禁止降版；歷史草稿 `0013_index_worker.sql.draft` 廢棄不套用），並同步更新 [ADR-M2-02-INDEX-AUTHORIZATION.md](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md)、[SCHEMA.md](../database/SCHEMA.md) 與 [M2-02-HANDOFF.md](M2-02-HANDOFF.md)。
  - 實測證據（全部於原生 WSL + 本機 Docker `29.9.3` 隔離容器實測）：
    - 單元測試：`PYTHONPATH=apps/api python3 -B -m unittest apps/api/tests/test_document_index_launchers.py apps/api/tests/test_document_index_broker.py apps/api/tests/test_document_index_worker.py -v` → **Ran 33 tests in 1.848s - OK (skipped=2)**。
    - 隔離 E2E（直接跑正式 `alembic upgrade head` 至 `0015_index_auth_consume`、冪等重跑與 `downgrade -1` 拒斥）：`python3 -B scripts/testing/run_index_e2e_isolated.py` → **3 passed in 3.78s**（含真實 MinIO 單租戶唯讀 `GetObject` + `NoDelete`、`--network=none` 容器解析、`document_chunks` 寫回、`log_parameter_max_length=0`/`terse` 伺服器端日誌脫敏、負向 PDF／跨租戶拒絕、`cidfile` 證實在途 DB 撤權與硬截止強殺零孤兒容器）。
    - 分階段授權測試集（對正式 `0013`–`0015` 驗證漂移攔截與雙登入消費）：`--epoch`（**26 passed**）、預設 `grant`（**44 passed, 1 deselected** + **1 passed, 44 deselected**）、`--consume`（**38 passed, 1 deselected** + **1 passed, 38 deselected**）。
    - M2-01 鍵登錄測試：`python3 -B scripts/testing/run_key_registry.py` → **42 passed**（9 + 10 + 1 + 22）。
    - `0015 head` 下之 M1 + M2-01 全套回歸（`test_document_registry_upload_no_delete.py`（排除舊 `0011` 行案例）、`test_document_upload_api.py`、`test_document_upload_state_postgres.py`、`test_documents_postgres.py`、`test_document_api_postgres.py`、`test_document_list_postgres.py`、`test_document_status_postgres.py`、`test_auth_postgres.py`、`test_auth.py`、`test_health.py`、`test_passwords.py`、`test_tokens.py`、`test_role_policy.py`、`test_create_tenant_postgres.py`、`test_disable_user_postgres.py`、`test_warehouse_scope_postgres.py`、`test_register_warehouse_postgres.py`、`test_email_unique_postgres.py`、`test_pdf_parser.py`）：**63 passed, 1 deselected in 10.36s**。
- **邊界與剩餘風險**：
  - `document_index_worker.run_job()` 持續維持停用（`UnsafeWorkerConfiguration`）；受控執行入口由 `document_index_broker.execute_supervised_index_job` 提供。
  - Cleaner `DELETE` 仍持續停用與封鎖，待後續獨立安全／架構審查解除 Write Fencing 阻擋條件後方可實作。
  - M2-03（Qdrant 向量嵌入、索引、Hybrid Retrieval 檢索、版本發布 `current_version` 切換與 SOP 問答）尚未進入實作。
  - 本輪僅執行單元與隔離容器測試，未重跑完整瀏覽器 Playwright M1 E2E（`scripts/testing/run_m1_e2e.py`；M1 身分與 API 已透過 `test_auth_postgres.py` 於 `0015 head` 驗證）。
  - 本輪獨立審查由 `agy-architect` 與 `agy-security-reviewer`（`Model: pro`，強制唯讀）替代執行；正式合併前如環境具備 `gpt-6.1-sol / high` 仍應補做最終覆核。

## 2026-11-23 M2-02 Python 可信 Broker / Writer / Watchdog 執行層完成

- 接續 `96a2001`，依 `agy-architect` 與 `agy-security-reviewer`（`Model: pro`，強制唯讀）前置設計與多輪複驗，新增 [document_index_broker.py](../../apps/api/src/document_index_broker.py) 與 [test_document_index_broker.py](../../apps/api/tests/test_document_index_broker.py)，並於 [test_index_auth_consume_postgres.py](../../apps/api/tests/test_index_auth_consume_postgres.py) 新增真實雙登入與 Watchdog 撤權整合測試。
- 實作雙角色介面與憑證隔離（`SqlBrokerDatabase`／`SqlWriterDatabase`、每次操作重驗 `_check_redacted_engine`、單租戶組態比對）、單調時鐘去偏與背景有界 `_renew_bounded` Watchdog（防止 DB 阻塞穿透硬截止）、NUL `\x00` 拒斥、`from None` 例外清洗、獨立新連線無原文 `reconcile_completion` 對帳與確定性 `invalid_pdf`/`no_text`/`limit` 收斂。
- 實際驗證結果：
  - `PYTHONPATH=apps/api python3 -B -m unittest apps/api/tests/test_document_index_broker.py apps/api/tests/test_document_index_worker.py -v`：**Ran 22 tests in 1.422s - OK（skipped=2，SQLAlchemy 容器內測）**
  - `python3 -B scripts/testing/run_index_grant_isolated.py --consume`：**38 passed, 1 deselected（13.55s）** ＋ **1 passed, 38 deselected（0.27s）**
- 雙角色 `pro` 唯讀獨立複驗皆 **PASS**；`document_index_worker.run_job()` 持續維持停用、`0013` 維持草稿、MinIO DELETE 維持禁止。經 Gitleaks 與 Hook 檢查後提交至本機 `dev/m2-02-wip`（不 Push），最新 SHA 以 Git 紀錄為準。
- 下一步：設計與實作無網路 Parser 容器隔離啟動器與監督配接、PostgreSQL 伺服器端 `terse` stderr 日誌脫敏驗證，以及隔離 MinIO + PostgreSQL 端到端整合。

## 2026-11-23 M2-02 `index_auth_consume` 隔離消費契約切片完成

- 於非沙箱模式確認 Docker CLI／Server 皆為 `29.9.3`，預設隔離 grant 測試基準通過（`44+1 passed`）。
- 依 `agy-architect` 與 `agy-security-reviewer`（`Model: pro`，強制唯讀）前置設計與多輪複驗，新增隔離消費原型 [index_auth_consume.sql.draft](drafts/m2-02/index_auth_consume.sql.draft)、[test_index_auth_consume_postgres.py](../../apps/api/tests/test_index_auth_consume_postgres.py) 並擴充 [run_index_grant_isolated.py](../../scripts/testing/run_index_grant_isolated.py) `--consume` 模式。
- 核心契約包含：`agent_index_broker`／`agent_index_writer` 雙角色分離、`agent_index_owner` 收斂至最小識別欄、`scope()` 雙向角色閉包與 `NOLOGIN` 殘留連線檢查、`lock_source` 嚴格消費 `index_auth_grant.accepted` 與 5 維 `auth_epoch`（無 grant 舊工作 fail closed、排除角色級 `document_acl`）、15 步共同線性鎖序、`stage_permits` 複合外鍵綁定 5 維世代與短期許可狀態機、單次 `clock_timestamp()` 判定期限與單一集合寫入 `finish`、`compute_completion_hash` 3VL 防護與無原文 `reconcile_completion`，以及 `cancel_job` 輪替收斂與防覆寫保護。
- 實際隔離 PostgreSQL 驗證結果：
  - `python3 -B scripts/testing/run_index_grant_isolated.py --consume`：**35 passed, 1 deselected（9.20s）** ＋ **1 passed, 35 deselected（0.26s）**
  - `python3 -B scripts/testing/run_index_grant_isolated.py`（預設 grant 回歸）：**44 passed, 1 deselected（4.23s）** ＋ **1 passed, 44 deselected（0.22s）**
  - `python3 -B scripts/testing/run_index_grant_isolated.py --epoch`（epoch 回歸）：**26 passed（0.51s）**
- 雙角色 `pro` 唯讀獨立複驗皆 **PASS**；未修改正式 Alembic、`0013` 維持草稿、`document_index_worker.py` 的 `run_job` 維持停用、MinIO DELETE 維持禁止。
- 本輪完成 2 項小任務後依 `AUTONOMOUS_LOOP.md` 規範暫停，經 Gitleaks 與 Hook 檢查後提交至本機 `dev/m2-02-wip`（不 Push），最新 SHA 以 Git 紀錄為準。下一步為 Python Broker／Watchdog 接線與獨立容器／Parser 隔離設計。

## 2026-11-23 M2-02 私有臨時目錄儲存能力探針實測通過

- 接續 `dc0b084`，經使用者授權於非沙箱真實 WSL Ubuntu 環境執行唯一一次 `python3 -B scripts/testing/pdf_sandbox/storage_capability_probe.py --execute`，exit code `0`，結果為 `{'probe_outcome': 'passed', 'probe_reason': None, 'cleanup_outcome': 'complete', 'cleanup_reason': None, 'artifact': None}`（無 `/tmp` 殘留）。
- 先前於終端沙箱內回傳 `preflight_rejected` 確認為沙箱隔離環境所致；真實原生 ext4 `/tmp` 下已完成 0700/0600 建立、`O_EXCL` 拒斥、跨程序 `flock` 衝突與釋放、`DirectChildSupervisor` 回收、file/dir `fsync` + `os.replace` 原子替換與逐一安全清理。
- 本探針任務至此結案，仍**不構成** durable intent、防回滾、真正 CAS、全域單寫入者或正式 Parser 隔離證據；未變更程式檔，沿用 `dc0b084` 之 98 tests OK 與雙 `pro` 唯讀複驗 PASS 紀錄。
- 僅更新本輪紀錄文件，經 Gitleaks 與 Hook 檢查後提交至 `dev/m2-02-wip`（不 Push）。目前環境無 `docker` 指令，暫停進入需 Docker／隔離 DB 之新任務，待使用者確認下一步。

## 2026-11-23 本輪停止：Antigravity 額度警戒與儲存探針切片保存

- 使用者告知額度接近警戒線，依 `AUTONOMOUS_LOOP.md` 完成本輪 2 項小任務與交接後停止；本環境（Antigravity CLI / Gemini 4 Hydrogen (Medium)）無法讀取官方剩餘額度百分比且無 `docker` 指令。
- 依使用者同意，建立強制唯讀（`EnableWriteTools: false`、`EnableSubagentTools: false`）自訂子代理 `agy-architect` 與 `agy-security-reviewer`（`Model: pro`）替代 `gpt-6.1-sol / high` 完成[儲存能力探針](M2-02-STORAGE-PROBE.md)雙輪獨立審查。首輪雙雙 REQUEST CHANGES（失敗清理狀態機、缺固定原因碼、`main(["--execute"])` 未攔截 `ProbeError`、`_child_lock_test()` 競態、`rmdir` 前先關 `directory_fd`、匯入觸及 DrvFS 及 `_verify_ext4`／`run_probe` 缺測試）。
- 修正 `storage_capability_probe.py`、`test_cleanup_storage_probe.py` 並僅為 `cleanup_experiment.py` 的 `DirectChildSupervisor` 新增唯讀 `@property returncode`；主代理實測探針單檔 **10 tests OK（0.141s）**、全 cleanup **98 tests OK（0.082s）**，雙角色獨立複驗皆 **PASS**。
- 依契約執行唯一一次真實 `python3 -B scripts/testing/pdf_sandbox/storage_capability_probe.py --execute`，於執行沙箱內回傳 `{'probe_outcome': 'rejected', 'probe_reason': 'preflight_rejected', 'cleanup_outcome': 'not_needed', 'cleanup_reason': None, 'artifact': None}`（exit 1，無 `/tmp` 殘留）。未重試、未放寬條件或繞過沙箱，**不得宣稱真實 ext4 探針通過**。
- 本輪僅選擇性暫存本次變更的 3 個程式／測試檔與 3 份交接／進度文件（排除工作區 86 個 CRLF/LF 純換行差異檔與既有未追蹤檔），經 `gitleaks 8.30.1` 與本機 `.githooks` 檢查後提交至 `dev/m2-02-wip`（不 Push），最新 SHA 以 Git 紀錄為準。
- 下一步：額度恢復後，於無沙箱 WSL 環境決定是否重跑唯一一次 `python3 -B scripts/testing/pdf_sandbox/storage_capability_probe.py --execute`（勿加外層 `-I`），並在可用 Docker 環境後依 [M2-02 交接確認清單](M2-02-HANDOFF.md)推進 `grant 消費與授權` 等未勾選項目。

## 2026-11-23 本輪停止：五小時剩 13%

- 官方五小時 used 87%／剩 **13%**，每週 used 72%／剩 28%；停止新任務、獨立審查與真實實驗，只保存交接文件，未使用重設額度。
- 本輪已提交 `dc5f6e3` 有界 checkpoint／例外鏈修正與 `4c4588b` 儲存唯讀查核；各自 Gitleaks／Hook 通過，未 Push。checkpoint 純切片已完成雙角色獨立複驗，唯讀查核也完成限定文件複驗。
- 後續私有目錄探針仍為未追蹤草稿，尚未雙審或真實執行，不納入本次文件保存提交；精確路徑與 SHA-256 見[探針交接](M2-02-STORAGE-PROBE.md)。三個原有未追蹤檔同樣保留。主代理全 cleanup **92 tests OK（0.050s）**，新增 4 項只有模擬拒絕／baseline，不證明 lock／write／rename／fsync／cleanup。
- 下一輪先核對官方額度、HEAD／Status 與草稿 hash，再依完整差異進行 Architect／Security Reviewer 複驗；未完成前不得執行 `--execute`、提交高風險程式或開放正式 Parser。最後文件保存 SHA 與 Hook 結果以 Git 紀錄為準。
- 本次停止保存僅 3 份狀態文件，差異重評加分 0、不含程式放行；已核對暫存內容一致、差異格式檢查及 3 檔 Gitleaks 通過，Hook 隨提交執行。

## 2026-11-23 私有臨時目錄能力探針（尚未執行）

- 唯讀前置查核已提交 `4c4588b`，3 檔 Gitleaks／Hook 通過。接續[功能探針契約](M2-02-STORAGE-PROBE.md)：命中並行／復原／清理／隔離安全強制條件，加分 0；兩角色已完成前置設計，實作及真實執行前仍須獨立複驗。
- implementer 僅負責新 `storage_capability_probe.py`，tester 僅負責新模擬測試。先取得缺 module 的 RED；之後 mock 單檔 4 tests OK，含合法 baseline、import／預設 CLI 不執行、root／UID／路徑／ACL／filesystem 不明拒絕；主代理全 cleanup 92 tests OK。完成時已達額度警戒，完整差異雙審未啟動，不提交這兩個程式檔。未執行 `--execute`、未建立私有目錄或進行真實清理，不能視為通過。

## 2026-11-23 控制端儲存環境唯讀查核

- checkpoint 純切片已提交 `dc5f6e3`，5 檔 Gitleaks 與 Hook 通過、未 Push。接續[儲存前置查核](M2-02-STORAGE-PREFLIGHT.md)，本項只讀現有環境，加分 0；另取得兩角色前置範圍建議，沒有修改權限或復原邏輯。
- 主代理以 WSL `/usr/bin/timeout 30 /usr/bin/python3 -I -B -` 單次 stdin 探查四個固定路徑，各 findmnt 上限 5 秒、只輸出白名單摘要，exit 0（0.260s）。有效／真實 UID 1000，repo 為 9p／DrvFS、0777，metadata 旗標未出現；`/tmp` 為 ext4／1777／sticky，home 為 ext4／1000:1000／0750。均為非 symlink 目錄、固定路徑解析相符；不列私人內容或印完整掛載選項。
- boot／time namespace 兩次摘要穩定、monotonic 有限不倒退，只代表本次觀察一致。flock／open flags 僅確認 API 存在；尚未核對完整祖先／ACL、實際寫入、鎖、rename、fsync 或耐久性。DrvFS 不作 POSIX store 證據，原生 ext4 只列未來私有臨時實驗候選；沒有建立目錄、鎖或任何寫入／清理／Docker 動作。
- 本項只新增觀察紀錄，未變更 source／API／Schema，未重跑無關的 88 項套件。兩角色限定文件複驗均 PASS、無必要修正，未重跑環境查核；沿用已核對的 Sol High 角色。完整暫存差異／Gitleaks／Hook 依提交檢查，不 Push。下一項已取得雙角色前置設計：只允許有界私有目錄功能探針，實作仍須獨立複驗，不能當成 durable intent 或正式放行。

## 2026-11-23 有界 checkpoint 與保守重啟觀察

- 接續 `b4f8a2d`，新增[checkpoint 契約](M2-02-CHECKPOINT-CONTRACT.md)、`cleanup_checkpoint.py` 與專用測試；implementer 唯一負責 source、tester 唯一負責測試，主代理整合文件。初評復原／安全強制條件，重要契約 +2、原跨重啟規格未明 +2，共 4 分；兩角色前置設計拆成純資料切片後，完整差異重評仍命中強制條件、重要契約 +2。
- 僅接受 4096 bytes 內的固定 14 欄 flat JSON，先掃結構再解碼；拒絕巢狀、重複／未知／缺鍵、錯型、非有限數字及過長數字 token。encode／decode／restart 均重新驗證固定 spec 與歷史狀態、版本、ID、原因及期限一致性。
- 重啟只回傳觀察：pending 分為 create_unknown，已綁 ID 分為 cleanup_unknown，intent 也不取得建立許可；原始歷史資料保留，三種操作授權均固定 False。不接受現在時鐘、不重用舊 monotonic、不產生可恢復 actor，也沒有檔案儲存、耐久性、防回滾或跨程序 CAS。
- 首次 RED 為缺少模組；首版全 cleanup 87 tests OK。安全獨立複驗發現 P2：except 內轉成固定錯誤仍經 context 保留底層 JSON／bytes。新增負測先在非法 UTF-8 與 malformed JSON 兩個 subtests 重現，再改為離開 except 後建立固定錯誤；實作者單檔 **11 tests OK（0.007s）**，主代理修後全 cleanup **88 tests OK（0.030s）**。例外 payload／鏈的保護不包含 traceback frame locals，未來記錄器仍不得收集區域變數或原文。
- Architect 與 Security Reviewer 修後限定複驗均 **PASS，P2 解除**，各自獨立單檔 11 tests OK（0.005s）；另各有 6／257 個額外負向探針通過，前置工程審查曾以實際 ledger 產生 47 個事件結果往返通過，探針不混入保存的測試方法數。兩角色最新 turn_context 已核對 gpt-6.1-sol／high，實作者為 gpt-6.1-terra／medium。
- 同步契約及交接、檢查註解／Docstring 與完整差異；僅新增此純模組、測試及文件，不變更 API／Migration／正式入口。5 個暫存檔已核對與已審工作檔一致、Gitleaks 掃描通過；Hook 隨提交執行，不 Push，結果與提交識別以 Git 紀錄為準。最近官方五小時剩 42%、每週剩 33%；下一項先做控制端儲存環境的唯讀可行性查核，不直接實作 store。

## 2026-11-23 RepoDigest 重審與 Canary 映像清理完成

- 使用者要求執行下一步後，官方五小時剩餘恢復為 99%、每週剩 42%；由 `40536b2` 接續，三個原有未追蹤檔與 ignored 證據保留。
- 本機 Docker 29.9.3／API 1.56／GitCommit `70efc0e`，DriverStatus 確認 containerd snapshotter。核對精確 commit 的 inspect／delete 來源，RepoDigest 可由本機 tag 與 target digest 合成，不代表必然 Push；詳見[完整來源及操作紀錄](M2-02-CANARY-IMAGE.md)。
- 初評與最後範圍重評命中刪除／復原與隔離安全強制條件，加分項 0。Architect／Security Reviewer 各自完成來源查證與限定清理重審；只允許精確自有 repository@target manifest 的唯一集合，其餘拒絕條件不變，單次非 force／no-prune／完整 ID 操作。
- 先前前置腳本額外假定 ArgsEscaped=False，實際為 True，故未操作（cleanup_attempts=0）；查核 Windows-specific 規格及本機 Config 定義後，兩角色再次同意只對該已知 Linux artifact 嚴格比 True，不變更通用 profile 或授權 runtime。
- 最終重新掃描 **17 個容器**（含停止、Image／Config.Image／image mount），無引用、集合穩定；所有原始 hash／ID／nonce／配置／builder／Engine 與來源條件符合。只執行 **1 次** `image rm --no-prune <原完整 ID>`；後查映像、tag、RepoDigest 均明確不存在，固定來源映像 ID 未變，結果 **CLEANUP_CONFIRMED**。
- 沒有重建、實驗容器 create／start／run、force、prune 或 volume 清除。ignored 目錄保留原始 unknown／前置拒絕及新 reconciliation-reviewed.json，沒有自動解鎖純資料 ledger，亦未宣稱跨重啟或無 TOCTOU 保證。
- 本項只更新文件與本機證據，沒有程式／API／Schema 變更，因此未重跑未受影響的 77 項純資料套件；實際驗證為來源查核、歸屬／引用掃描、單次清理及後查。兩角色本輪實際執行紀錄已核對為 gpt-6.1-sol／high；完整暫存差異與工作檔一致、3 檔 Gitleaks 掃描通過，Hook 隨提交執行。不 Push，SHA 以 Git 紀錄為準。

## 2026-11-23 本輪再次停止：五小時剩餘 15%（上一輪）

- 官方最新 used 85%／五小時剩餘 **15%**，每週 used 58%／剩餘 42%。依使用者持續至警戒線指示，停止新任務、審查與實驗，只完成當前成果保存；未使用重設額度。
- 本輪已提交 `c7080b5` 固定容器觀察契約、`e5a6093` 記憶體 ledger，主代理全 cleanup **77 tests OK**，兩角色獨立複驗及各自提交 Hook 通過，未 Push。
- Image-only Dockerfile 已獲兩角色限定靜態複驗；實際 build 成功，但整體 probe 因 RepoDigests 非空而 **UNCONFIRMED**，未達已審清理條件。沒有清理嘗試或實驗容器 create／start／run；不宣稱完整驗收通過。
- 本次測試映像與 ignored 證據目錄均保留，參見 [canary 實驗紀錄](M2-02-CANARY-IMAGE.md)。下一輪先核對 RepoDigest 與完整產物歸屬、獨立重審清理，不得盲刪、重建或放寬政策。private userns、持久化、raw adapter、外部監督及真實四窗口仍待驗。
- 三個原有未追蹤檔保留；最後 WIP 保存提交以 Git 紀錄為準。完整暫存差異已與已審工作檔核對一致、4 檔 Gitleaks 掃描通過；Hook 隨提交執行。

## 2026-11-23 M2-02 Image-only canary 配置驗證（清理受阻）

- ledger 已提交 `e5a6093`，掃描與 Hook 通過；全 cleanup 77 tests OK。接續唯讀 Docker／builder／固定來源查核，未修改 daemon 或啟動實驗容器。
- 依兩角色前置與最終靜態複驗新增 `canary.Dockerfile`，固定 digest、scratch + stage COPY、固定三項 Env／非 root／sleep argv／Healthcheck NONE；沒有 RUN／ADD／ARG／宿主 COPY。獨立審查僅允許 image-only build／inspect 與符合嚴格歸屬條件後的一次非 force 清理。
- 實際 build 成功，但 inspect 發現新產物 RepoDigests 有 1 筆，違反本次已審的清理前置條件；流程回 **UNCONFIRMED**、build_or_inspect_unknown、previous_state=build_confirmed。未執行清理、重試、force、prune 或實驗容器 create／start／run。
- 後續單次唯讀診斷確認 Env／UID:GID／工作目錄／固定命令／Healthcheck 等配置相符，來源映像沒有 OnBuild；不能把此有限證據改寫成整體 PASS。private user namespace 仍未獲證，API 1.56 raw adapter 未實作。
- [實驗證據與未完成限制](M2-02-CANARY-IMAGE.md)已記錄。ignored `test-results/canary-image-e954f34b1ff5ab713a72acf4b60661ec/` 保留 intent／iid／context；本次建置映像亦保留，未將原始輸出或憑證提交 Git。
- 最近官方額度五小時剩餘 16%、每週剩餘 43%，接近警戒；只整理當前實驗與恢復點，提交前仍檢查暫存差異、Gitleaks、Hook。下一步先核對 RepoDigest 語意及產物歸屬並獨立重審受控清理，不能直接刪除或放寬政策。

## 2026-11-23 M2-02 單筆實驗 ledger 純資料模型

- 固定容器觀察契約已提交 `c7080b5`，掃描及 Hook 均通過、未 Push。接續[ledger 契約](M2-02-LEDGER-CONTRACT.md)，由 `implementer` 唯一負責新 `cleanup_experiment_ledger.py`、`tester` 唯一負責新測試；沿用已核對 Terra Medium 與兩位 Sol High 角色。
- 初評及完整差異重評命中復原／隔離安全強制條件，加分項 0；Architect 與 Security Reviewer 完成前置設計及最後差異複驗，均通過，無必要修正。
- 只以記憶體模型保存 intent／create_pending／created_bound／spec_matched；unknown 與 intent_expired 是吸收態，完整 ID 不改綁。match 重跑原 spec 的完整 validator；版本優先於期限與事件，失去可信時間或結果不明時保留 unknown，no-op 不刷新期限或版本。啟動授權永遠 False。
- 首次 RED 為模組尚不存在。之後修正測試對標準庫 replace(init=False) 的例外期望（ValueError，不是模型行為修正）；最新單檔 **12 tests OK（0.005s）**。主代理 WSL 全 cleanup **77 tests OK（0.023s）**。
- Security Reviewer 獨立 **12 tests OK（0.004s）**及 **40 組 unknown 探針通過**；Architect 獨立 **12 tests OK（0.003s）**及 **104 情境通過**。額外探針未計入保存測試方法數。型別、身份、未知與錯序、版本及期限均完成限定複驗。
- 沒有持久化、跨程序 CAS、全域唯一登錄、Docker／時鐘／檔案／信號 adapter、外部監督 ACK 或真實入口。新增 ledger 不代表舊 unknown 被解決；資料快照不能用作啟動許可。
- 同步規格、交接及進度；完整暫存差異與已審工作檔一致、6 檔 Gitleaks 掃描通過。Hook 隨提交執行，結果與 SHA 以 Git 紀錄為準。最近官方額度五小時剩 40%、每週剩 46%；續作前再查。
- 下一步先做現有 Docker 目標及隔離能力的唯讀前置查核，確認真實有界探針所需條件，不修改 daemon、不放寬固定政策；持久化、raw adapter 及外部監督仍須各自設計與審查。

## 2026-11-23 恢復續作：固定容器觀察契約

- 使用者要求繼續後，官方五小時剩餘恢復為 99%、每週剩餘 55%；由 `dev/m2-02-wip`／`ffdcb59` 接續，三個既有未追蹤檔保留。沿用規格／介面設計與測試先行，未啟動真實四窗口。
- [固定容器契約](M2-02-CONTAINER-CONTRACT.md)限定無宿主掛載、固定 sleep argv／環境及完整安全政策；新 `cleanup_container_spec.py` 提供不可變 spec／profile／觀察 DTO 與嚴格比對。成功僅為 created_spec_match，start_authorized 永遠 False；不解析原生 inspect，不含 Docker adapter、ledger 或監督 ACK。
- 初評及完整差異重評命中隔離／安全與復原強制條件，加分項皆 0。Architect 與 Security Reviewer 完成前置審查及修正後複驗，最終均通過。實作回合 `01a20735-9ce6-7ab3-9c26-cde0e9e7d079` 為 `gpt-6.1-terra`／`medium`，審查回合沿用 `01a20632-5836-7822-8250-67819bb6f10a`、`01a20632-3bd3-74c0-b699-82a4e4cf6165`，本輪實際 `gpt-6.1-sol`／`high` 均已核對。
- 新測試先 RED（ModuleNotFoundError）；初版 8 項及全 cleanup 64 項通過，但獨立探針重現 2,000 層 tuple 外拋 RecursionError 的 P2。先補建構時拒絕回歸取得 1 error，再限制每欄兩層 tuple／每 tuple 8 項，防止無界遍歷。
- 最終主代理 WSL `python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p "test_cleanup*.py" -q`：**65 tests OK（0.021s）**。兩審查者獨立新單檔各 **9 tests OK（0.004s）**，相關深度／寬度探針通過，P2 已解除。
- 新增實作、測試及規格文件；同步交接與進度。沒有修改 API／Schema／Migration、Launcher、Bootstrap、Worker 或真實入口，未操作 Docker 或信號。完整暫存差異與工作區核對一致、6 檔 Gitleaks 掃描通過；Hook 隨提交執行，結果與 SHA 以 Git 紀錄為準，不 Push。
- 下一最小切片為純資料 ledger：建立意圖、create_pending／create_unknown、完整 ID 綁定與 spec_matched；仍不授權 start，持久化與外部監督另驗。最近查詢五小時剩餘 73%、每週剩餘 51%，續作前再查額度。

## 2026-11-23 自主續作停止：五小時剩餘 15%（上一輪）

- 依使用者「完成即接續直到額度警戒線」指示，本輪接續保存 `a8df3d2`（固定 epoch 驗證入口）、`c498220`（四窗口模擬編排）、`73eb79e`（純資料 marker parser）；各項暫存差異、Gitleaks 及實際提交 Hook 均通過，未 Push。
- 最後官方查詢：五小時 used 85%／剩餘 **15%**，每週 used 44%／剩餘 56%。已停止新工作，不啟動新實作、審查或實驗，也未使用重設額度。
- 最新主代理 WSL cleanup 回歸 **56 tests OK**；新增固定 epoch 模式 **26 passed**，預設 grant **44＋1 passed**。均為各自範圍的證據，未執行真實四窗口、正式 Parser／Worker、完整 E2E、真實斷線／故障切換、各層日誌或前端驗證。
- 警戒線前已在進行的 Architect 僅回傳現有容器邊界設計，未再操作 Docker；主代理只做唯讀 Docker info（cgroup v2／cgroupfs、builtin seccomp／cgroupns）。[容器邊界與外部監督提案](M2-02-STAGE-PROTOCOL.md)已保存，仍待 Security Reviewer 獨立審查與任何實作／測試，不構成放行。
- 下一步：額度恢復後先完成容器提案安全審查，再做純資料規格、inspect 核對與 ledger 的 mock 狀態轉換。不得直接啟動容器、移除 `run_stage` 封閉例外或放行正式 Migration。
- 本輪原有未追蹤 `pdf_parser_container_test.py`、ZIP 快照及 `test_cleanup_identity.py` 原樣保留；最後停止文件提交 SHA 以 Git 紀錄為準。其餘本輪程式／測試成果均已提交到本機 WIP。

## 2026-11-23 M2-02 純資料控制 marker 解析

- 四窗口模擬編排已提交 `c498220`，暫存掃描與 Hook 均通過、未 Push；接續純資料格式驗證，未接入真實控制通道或程序 adapter。
- 新增 `cleanup_control_protocol.py`、`test_cleanup_control_protocol.py`；只接受有界的 canonical ASCII spawn／stage 兩行，提供增量 feed 與完整 finish，不接受額外資料、重播、錯序、無效 PID 或時鐘。PID 只作觀察提示，錯誤採固定訊息並永久封閉實例。
- 初評與差異重評命中不可信輸入安全邊界強制審查，各加分項 0；Security Reviewer 前置及最後複驗 PASS，無必要修正。角色 `01a20632-3bd3-74c0-b699-82a4e4cf6165` 本輪實際 `gpt-6.1-sol`／`high` 已核對。
- 測試先因模組尚不存在而 RED；主代理 WSL `python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p "test_cleanup*.py" -v` 為 **56 tests OK（0.027s）**，含新 11 個方法及多種切分／負向 subtest。Security Reviewer 獨立新單檔 **11 tests OK（0.002s）**，另 **258 個負向探針通過**；探針未計入保存測試方法數。
- [模擬與控制協定文件](M2-02-STAGE-PROTOCOL.md)已同步。舊 `_read_control`、Launcher、Bootstrap 與 `run_stage` 未改；未讀寫真實 fd、啟動子程序或發信號。此處只證明格式，不證明 marker 來源、PID 身分、可信 READY 或整組清理。
- 完整暫存差異檢查與 5 檔 Gitleaks 掃描通過；Hook 隨提交執行，結果與提交 SHA 以 Git 紀錄為準。最近官方五小時剩餘 19%、每週剩餘 57%；續作前重新查詢，≤15% 不啟動新任務。下一步為獨立實驗容器邊界及外部監督設計，不能直接接入真實四窗口。

## 2026-11-23 M2-02 四窗口模擬編排

- epoch 驗證入口已以 `a8df3d2` 保存，暫存掃描與 Hook 通過、未 Push。接續先完成四窗口模擬編排，不直接移除真實入口的拒絕例外。
- 命中復原及安全邊界強制升級，各加分項 0。Architect 與 Security Reviewer 前置設計均要求 mock-only，最終差異複驗分別 Approve／PASS。沿用已核對實際 `gpt-6.1-sol`／`high` 的角色回合 `01a20632-5836-7822-8250-67819bb6f10a`、`01a20632-3bd3-74c0-b699-82a4e4cf6165`。
- 新增 `cleanup_stage_protocol.py` 與 `test_cleanup_stage_protocol.py`；只由測試替身編排一次 start／stage／stop／reap／觀察退出／關閉資源。結果分開保存直接子回收、非空觀察集合退出及資源關閉；整組清理固定 unproven。普通例外不留原文，BaseException 清理後繼續傳出；沒有 OS／程序 adapter、CLI 或真實接線。
- 測試先因模組尚不存在而 RED；實作後主代理 WSL 全部 cleanup 測試 **45 tests OK（0.024s）**，包含新增 9 個測試方法及多項 subtest。兩審查角色獨立跑新檔皆 **9 tests OK**；Architect 額外全 mock 中斷探針 **12 情境通過**。未啟動真實子程序或發信號。
- [四窗口契約與待驗邊界](M2-02-STAGE-PROTOCOL.md)記錄環境、流程、官方 pidfd／Bubblewrap／cgroup 來源與限制。本機 cgroup 未獲可寫委派；Launcher 仍有舊數字 PID 終止路徑，控制 marker 也不是可信身分證據，因此真實四窗口維持阻擋。完整程序群組清理仍須獨立邊界與外部監督者。
- 完整暫存差異檢查與 5 檔 Gitleaks 掃描通過；Hook 隨提交執行，結果與提交 SHA 以 Git 紀錄為準。下一個獨立小步為嚴格 marker parser 的純資料驗證，之後才設計真實容器邊界；Worker／正式 Migration 持續封閉。

## 2026-11-23 M2-02 獨立 epoch 驗證入口

- 接續使用者自主開發授權；先發現工作目錄已切回 `main`／`1a2175f`，核對無受追蹤差異、既有三個未追蹤檔無目標衝突後，切回含 `61ba73d` 的 `dev/m2-02-wip`。未覆蓋檔案或修改歷史。
- 既有 runner 新增固定 `--epoch` 布林模式；測試檔、旗標及選取條件只來自內部常數，外層參數不傳至巢狀 runner。epoch 使用一個全新 0012 DB 按原始順序跑全集，預設 grant 仍使用兩個全新 DB。工作區及正式 Migration 不變。
- 範圍為隔離安全測試工具，命中授權測試與隔離安全邊界強制審查；各加分項 0。Sol High Security Reviewer 前置與差異複驗均 PASS；回合 `01a20632-3bd3-74c0-b699-82a4e4cf6165` 本輪實際 `gpt-6.1-sol`／`high` 已核對。這不是正式授權流程放行。
- 先以臨時副本獨立跑 epoch **26 passed（0.50s）**；新增入口後執行 `python3 -B scripts/testing/run_index_grant_isolated.py --epoch` 為 **26 passed（0.51s）**，再跑預設入口為 **44 passed, 1 deselected（4.43s）** 與 **1 passed, 44 deselected（0.27s）**。三個工具測試集合成功退出，專屬資源由 runner finally 清理。重跑是為驗證新增模式及預設相容性。
- 使用本機 Docker context、internal network、PostgreSQL tmpfs、唯讀測試副本；client Linux UID 65534，資料庫為一次性管理帳號以測試 DDL，不能稱為低資料庫權限測試。未呼叫 MinIO、未驗真實斷線或 grant 消費。正式 Worker／Parser 仍停用。
- 完整暫存差異檢查與 3 檔 Gitleaks 掃描通過；Hook 隨提交執行，結果及提交 SHA 以 Git 紀錄為準。接續獨立的四窗口模擬編排切片。

## 2026-11-23 M2-02 Parser 回收兩項修正

- 依使用者指示先提交審查文件 `3cca198`，再執行回歸測試與修正。使用 Git 工作流程、測試先行及分段實作方式；未啟動其他功能開發。
- 兩項 P2 範圍限停用回收原型；命中復原強制升級，各加分項皆 0，仍取得 Architect 前置設計及最終獨立複驗。完整差異包含前輪暫存的 `DirectChildSupervisor`；主代理核對審查回合 `01a20632-5836-7822-8250-67819bb6f10a` 本輪實際執行為 `gpt-6.1-sol`／`high`。
- `cleanup_experiment.py` 新增明確的 fd 清理不確定例外，終止於 `cleanup_unconfirmed` 且保留註冊；pin 驗證、pinned／unpinned waitid、waitpid 的 ECHILD 永久阻止後續 wait。新增 `test_cleanup_recovery_regression.py` 7 項全模擬案例，保留正常自然退出對照。既有 29 項原始測試與隔離副本未改。
- 測試子代理嘗試 WSL agy CLI，以 `/tmp` plan／sandbox 模式取得純文字建議；未提供專案內容，未採用與保留未清理狀態契約牴觸的解除追蹤建議。實作及 Sol High 複驗由本工作流程完成。
- 修正前首四項新增案例為 **3 failures、1 error**；最終主代理 WSL `python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p "test_cleanup*.py" -v` 為 **36 tests OK（0.019s）**。兩個 Python 檔語法編譯通過；Architect 另以 Windows 受控替身／全 mock 獨立跑出 **36 tests OK（0.013s）**，其 WSL 存取被沙箱拒絕，未宣稱為原生 Linux 實測。
- Architect 判定兩項 P2 均解除，完整受審差異可提交至保持停用的 WIP，無必要修正。退出條件已達成，詳見 [追加修正與複驗紀錄](M2-02-REVIEW-20261123.md)。最終暫存差異檢查與 5 檔 Gitleaks 掃描通過；Hook 隨提交執行，結果與本項 SHA 以 Git 紀錄為準。最後查詢官方額度五小時剩餘 49%、每週剩餘 61%。
- 真實四窗口、Worker、正式 Migration 均維持封閉；未執行真實程序中止、MinIO、各層日誌、完整 E2E／回歸或前端測試。此兩項修正不代表完整 M2-02 驗收，不 Push。下一步先設計及獨立審查四窗口流程。

## 2026-11-23 M2-02 審查環境接續

- 依 [交接清單](M2-02-HANDOFF.md)完成本輪限定審查，詳見 [審查報告](M2-02-REVIEW-20261123.md)。起始 `dev/m2-02-wip`／`9c1bd38`；保留既有暫存與未追蹤變更，未修改原型程式、Commit 或 Push。
- 命中授權、交易、並行及復原強制條件，Migration／約束 +2、跨模組 +2，共 4 分。已從角色來源及本輪 `turn_context` 核對 Security Reviewer `01a20632-3bd3-74c0-b699-82a4e4cf6165`、Architect `01a20632-5836-7822-8250-67819bb6f10a` 均為 `gpt-6.1-sol`／`high`。
- 經提升執行權限確認 WSL Ubuntu／Docker Server `29.9.3` 可用。官方額度查詢當時五小時剩餘 68%、每週剩餘 64%；ZIP 與兩組隔離副本雜湊符合交接文件。
- 主代理重跑假程序測試 **29 tests OK**；兩個一次性 PostgreSQL grant 集合為 **44 passed, 1 deselected** 與 **1 passed, 44 deselected**。grant 建立端限定靜態複驗未見新增可利用缺陷；未重跑獨立 epoch 測試全集，未驗 MinIO 或真實網路故障。
- Architect 以全 mock 重現兩項 P2：pin 失敗路徑的 fd 關閉錯誤可能誤報 closed；ECHILD 後重試數字 PID 回收可能接受新子程序。29 項既有測試未覆蓋這兩條狀態轉換，須補回歸案例、修正並獨立重驗。
- `run_stage` 與 Worker 維持拒絕；grant 消費、正式 Parser 隔離、各層敏感日誌及完整 E2E／回歸未完成，整體仍為 REQUEST CHANGES。原有三個暫存檔 Gitleaks 通過；未執行提交 Hook。下一個最小工作為 Parser 兩項回收修正。

## 2026-11-23 M2-02 DirectChildSupervisor 補齊與交接

- 於 `dev/m2-02-wip` 接續；保持 Worker `run_job` 停用、`0013`／epoch／grant 維持草稿、不操作正式資料或 MinIO DELETE、不 Push。
- 任務一（測試清理安全原型）：於 [cleanup_experiment.py](../../scripts/testing/pdf_sandbox/cleanup_experiment.py) 補齊 `_waitid_pid_nonreaping` 與 `DirectChildSupervisor`（pin 失敗保留 `_OWNED_CHILDREN` 註冊且絕不發訊號，wait owner 不確定、`waitpid` 狀態不符或 `os.close` 失敗皆 fail closed）；`run_stage` 維持強制拒絕。執行 `python3 -m unittest discover -s scripts/testing/pdf_sandbox -p test_cleanup_identity.py -v`，結果 **29 passed（Ran 29 tests in 0.017s - OK）**。因目前環境無法確認／調用 `gpt-6.1-sol`／`high` 獨立審查，真實四窗口繼續停用，待 Sol High 複驗後再行評估。
- 任務二（隔離 grant 驗證）：於已啟動的 Docker Desktop（Server `29.9.3`）執行 `python3 scripts/testing/run_index_grant_isolated.py`，隔離 PostgreSQL 測試結果為 **44 passed, 1 deselected** 與 **1 passed, 44 deselected**（維持既有測試邊界：`verified` 為合成輸入，未驗 MinIO 與真實斷線）。
- 依 `AGENTS.md` 規範（無法取得官方剩餘額度時最多完成兩項小任務即停止，且缺少可核對的 `gpt-6.1-sol`／`high` 獨立審查時不得推進高風險實作與放行），本輪轉為交接模式，暫停新工作並提交目前 WIP 進度。

## 2026-11-23 M2-02 本機 WIP 保存

- 依使用者指示從 `1a2175fcee7c2d1602ecc8315148b893dc80718a` 建立 `dev/m2-02-wip`；不修改或刪除既有未提交程式。此分支僅供本機交接，禁止 Push、Merge、部署或啟用。
- 初評涉及租戶／ACL、交易、鎖、並行、復原及資料庫約束強制條件；Migration／約束 +2、跨模組 +2，共 4 分。Architect 審查回合 `01a2061d-3df6-7bb1-9556-b4afa299dcb9` 及 Security Reviewer 回合 `01a2061d-2366-7da0-bc21-37f822fc0761` 已由執行紀錄確認為 `gpt-6.1-sol`／`high`。獨立審查僅針對停用狀態的 WIP 保存，未發現 Critical／High 保存阻擋；不代表程式安全驗收或放行。
- [交接清單](M2-02-HANDOFF.md)逐項分類 27 個來源檔。兩個會被 pytest 自動收集的測試保留原本未追蹤檔，並以內容雜湊相同的 `.py.wip` 副本納入隔離；原始檔仍會影響目前工作區測試，需在乾淨的 Git 樹驗證 WIP。ZIP 保留本機，不納入提交。
- Gitleaks 8.30.1 掃描來源及 ZIP 解壓文字；ZIP manifest 的四個 generic-api-key 命中均逐一核實為對應檔案 SHA-256 雜湊誤判，未建立豁免。Worker 與真實清理入口保持拒絕；0013／epoch／grant 位於正式 Alembic 路徑之外。提交前仍須檢查完整暫存差異及執行 Staged Gitleaks／Hook。
- WIP 的測試可能未完成或失敗；須持續依 [M2-02 交接確認清單](M2-02-HANDOFF.md)處理 grant 消費、Parser 清理與隔離、敏感日誌和端到端，並在合併／部署前完成完整 Sol High 審查。不得以本次 WIP 保存審查取代功能驗收。

## 2026-11-22 M2-02 WIP 版本控制盤點（暫停）

- 使用者要求檢查未提交成果、建立 `dev/m2-02-wip` 並評估保留停用的 WIP；開始查詢時官方五小時額度剩 **5%**，依既有停止條件未啟動分支建立、WIP 提交或程式修改。
- `HEAD` 為 `1a2175fcee7c2d1602ecc8315148b893dc80718a`；盤點時暫存區與受追蹤檔差異均為空，有 **27 個未追蹤來源檔**與一個既有 ZIP 快照。快照清單為 29 個檔案且逐檔雜湊符合；對 27 個來源檔的暫存複本執行 Gitleaks，未發現機密。此不取代提交前 Staged Diff、Gitleaks 與 Hook。
- `AGENTS.md` 要求高風險差異的指定審查未完成時暫停提交，與允許未完成審查的停用 WIP 保存有衝突；尚未修改該規範或完成新的獨立 WIP 審查。Worker `run_job` 與 Parser 真實四窗口入口均明確拒絕執行；Migration 草稿仍不在 Alembic 路徑。額度恢復後應完成完整分類、依使用者同意的規範處理方式建立 WIP 分支、獨立審查停用邊界與暫存掃描，再更新交接及決定提交。

## 2026-11-22 M2-02 grant 與清理驗證續作

- 五小時額度恢復後續接，保留所有未提交成果；Worker 保持停用、0013 保持草稿，未執行 Cleaner DELETE、提交或 Push。現有文件恢復點為 `ce0e68a145ad8ec373d2ed49844727780e6d7a61`，不含未驗收程式。
- grant 原型先於隔離 PostgreSQL 執行 **28 passed**；其後補齊同鍵並行、撤權／完成鎖序、有效異租戶身分混搭及真正安裝前既存 0012 工作。主代理用 `python scripts/testing/run_index_grant_isolated.py` 在兩個一次性環境重跑，主要集合 **44 passed、1 deselected**，既存工作集合 **1 passed、44 deselected**。`verified` 為合成輸入，提交不明為實際成功後在應用層注入例外；未驗 MinIO、真正網路斷線或 failover。
- Sol High 在隔離原型範圍確認上傳 owner 可被登入角色繼承以偽造 grant 的 High 已關閉；其後提出的對帳前後快照與真實異租戶 SQLSTATE 兩項測試 Medium，修正後受影響案例 **2 passed、43 deselected**，Sol High 唯讀複驗通過。前述 44+1 是這兩項最後修訂前的完整結果；消費端 grant／世代核驗、階段許可、可信 Parser、部署及端對端尚未完成。實際審查回合的模型／強度已確認為 `gpt-6.1-sol`／`high`。
- Parser 清理測試曾補強僅允許經核驗的直接 `Popen` 子程序發訊號，後代僅觀察；Sol High 限定原語靜態複驗未見新 High，但 pin 失敗後的回收與未清理狀態尚未完成。原完整草稿保留為非執行 `.snapshot`。最新假程序測試為 **29 tests、6 errors**（`DirectChildSupervisor` 尚未實作），之後的測試調整未重跑；`run_stage` 仍強制拒絕，未執行真實四窗口或對真實程序發訊號。
- 最後查詢五小時額度剩餘 **14%**，依使用者指示停止新工作。尚無可宣稱完成並驗收的程式功能階段，所有程式、測試及 Migration 草稿保留未提交；不得啟用 Worker、正式化 0013、執行 Cleaner DELETE 或開始 Embedding／Qdrant。
- 使用者要求未驗收時也保留可交接的恢復點。由於未解除 High 的程式差異尚缺必要 Sol High 複驗，依專案風險政策不納入程式 Commit；已建立 [交接確認清單](M2-02-HANDOFF.md)與本機 `drafts/m2-02-uncommitted-20261122.zip`，包含當時 29 個未提交檔案的 SHA-256 清單。建立前 Gitleaks 通過，逐檔讀回雜湊符合；快照不在 Git 提交內，原工作區保留。

## 2026-11-20 M2-02 授權與隔離續作

- 使用者要求按完成階段建立可恢復 Commit；授權 ADR 與當時進度已以 `ce0e68a145ad8ec373d2ed49844727780e6d7a61` 建立文件階段 Commit，暫存 Gitleaks 與 Git Hook 均通過。該提交只含文件，不代表未追蹤的程式草稿已提交或驗收；未 Push。
- 授權世代獨立原型在一次性 PostgreSQL **26 passed**，Sol High 限定範圍複驗未見新 High；部署仍須維護窗口禁止新連線及權限變更，備份還原／故障切換仍須外部復原世代或受控對帳。未正式套用。
- 新增隔離 grant 原型：在 0012 前向替換函式中嘗試同交易保存工作、來源 attempt 與五個世代快照，隔離 PostgreSQL **11 passed**；`verified` 為合成測試輸入，未驗 MinIO。Sol High 發現上傳 owner 的成員可繞過 Session／ACL 直接偽造 grant 的 High，以及分開安裝時未完整重驗 epoch 邊界；正在修正，尚不得視為可信 grant。
- 既有 Parser 實驗新增四個 Launcher SIGKILL 窗口，**1 passed（4 subtests）**；每個合成場景追蹤四個 pidfd 並觀察程序退出。解析窗口為合成回呼，pidfd 可讀不證明 zombie 已回收；Launcher 自身清理、不可變 rootfs、正式部署與跨工作完整隔離仍待驗。
- 上述四窗口結果經 Sol High 複審發現測試程式存在 PID 重用後誤殺無關程序的 High：舊版僅保存 PID，未在 pidfd 開啟時核對發現當下的啟動時間與父子身分。舊測試不得再執行或作放行證據；需先修正身分核驗、補負測，並由 Sol High 重驗後才可安全重跑。
- Worker 日誌探針補上提交成功後注入回覆遺失；一次性 PostgreSQL 的合成應用程式／資料庫日誌測試通過，不證明真實網路中斷或代理／APM。SQLAlchemy DEBUG 漂移防護與實際 bind 變動的無網路容器單元測試 **16 passed**。Worker 入口仍停用；0013、epoch、grant 均為未提交草稿，完整安全審查仍為 REQUEST CHANGES。
- Sol High 發現 grant 的 `agent_upload_owner` 權限可能被可登入角色或 ADMIN-only 路徑取得，直接偽造工作與 grant；分開安裝時也須重驗 epoch 不變條件。grant 草稿已開始加入 owner／角色閉包與 epoch 漂移檢查，**新增負測尚未執行、修正未經獨立複驗，High 不得視為解除**。最近一輪乾淨正向 **11 passed** 不涵蓋新增負測；強制 grant INSERT 失敗的原子回滾、NOLOGIN 活躍 backend 及完整偽造負測仍待完成。
- Sol High 發現 Parser 清理實驗的 PID 重用可能誤殺無關程序。已停止四窗口實測，`run_stage` 入口強制拒絕；PID／starttime／父程序世代核對仍未接線。假 `/proc`／pidfd 負測的首次 RED 為 **6 errors**（實作尚不存在），修正後尚未重跑。先前 1 passed 不得用於放行；必須先完成身分核對、負測及 Sol High 重驗，才可考慮安全重跑。
- 依使用者指定的五小時視窗，官方額度降至 **14%** 後停止新工作；上述未完成 SQL／測試與 Parser 實驗皆保留未提交。文件恢復點 `ce0e68a145ad8ec373d2ed49844727780e6d7a61` 只包含授權 ADR 與當時進度，**不包含未驗收程式**。未 Push；Worker 保持停用、0013 保留草稿、禁止 Cleaner DELETE。
- 2026-11-22 恢復後，grant 原型在一次性 PostgreSQL **28 passed、0 skipped**，涵蓋 ADMIN-only、舊連線、runtime 偽造與 grant 寫入失敗回滾；`verified` 僅為合成輸入，未驗 MinIO。其後代理回報補充測試，但執行器來源待核對。Sol High Security Reviewer 靜態複驗先前直接偽造 grant 的 High 在隔離原型範圍內已關閉；指出所稱提交回覆遺失案例僅測正常提交後重播，不能算故障注入，且錯配測試尚缺真實異租戶／其他有效身分。Worker 與正式授權流程仍未完成。
- Parser 清理測試的身份原語假測試 **14 passed**；Sol High 指出同 clock tick 的 PID 重用仍無法以 starttime 證明安全，且新原語尚未接入實際流程。`run_stage` 繼續拒絕執行；建議合成測試只對自行建立且尚未 reap 的直接子程序發訊號，後代只觀察。正式全組清理仍需可證明歸屬的獨立 cgroup／container，不能以假測試放行。

## 2026-11-16 M2-02 授權模型續作

- 保留既有未提交成果，起始 HEAD 為 `83dd2be1ccfef0815ea0663b65f6701072a7bf5f`。Worker 入口仍停用，0013 仍為草稿；未操作正式資料、執行 MinIO 物件 DELETE、提交或 Push。初評命中租戶／ACL、交易與鎖、並行及復原強制條件；Migration／約束 +2、跨模組 +2，共 4 分。
- 新增 [索引授權 ADR 提案](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md)：已接受工作使用單租戶服務身分與原發起者目前授權；接受後一般登出／Session 到期不取消工作，撤權、停權或降權則依共同鎖序及授權世代阻擋。已核發許可與在途資料需要獨立 watchdog 和有界取消，不能宣稱即時撤回。原 actor、不可變 grant、世代向量、可信寫回與 Parser 啟動器尚未實作。
- Architect 前置設計與 Security Reviewer 獨立設計複驗的實際回合，已從執行紀錄確認為 `gpt-6.1-sol`／`high`；ADR 最終設計未見 High，但完整 Worker／0013 的 REQUEST CHANGES **未解除**。期限內接受完成轉移與實際 COMMIT 期限是不同契約；完成後的授權、租約及世代仍需在受信任交易邊界驗證。
- 對既有 `apps/api/tests/test_document_index_worker_postgres.py` 新增兩種提交競態：`finish` 返回後等待資料庫時鐘越過租約，另一 Worker 的 claim 等待 PostgreSQL 鎖；先提交保留一組 Chunk、先回滾則新 token 可接手。原版測試未核對持鎖 backend 或鎖類型。隔離 PostgreSQL 測試 **19 passed、0 skipped**，使用暫存複本套用草稿，未將 0013 放回正式 Migration 路徑。此結果不證明 COMMIT 發生在到期前，也未修復 runtime 仍能呼叫 `finish` 提交自選 Chunk 的可信 Writer 問題。
- Sol 複審指出原測試未核對阻擋程序；後續以 `pg_backend_pid()` 與 `pg_blocking_pids()` 比對 finish 交易，並限制等待事件為 `transactionid`／`tuple`。修訂後只重跑兩個受影響案例，結果 **2 passed、17 deselected**；不主張直接等待 job row。前述 19 passed 為強化斷言前的完整專項結果。
- 後續仍須完成可信入隊 grant、完整不可重用授權世代與所有撤權入口、受限 Writer、階段許可及取消、Parser 啟動器／隔離／清理、敏感日誌，以及完整 Upload → Worker → Parser → Chunk 測試。修復後依完整差異重評風險並由 Sol High 獨立複審；未滿足前不得正式化 0013 或啟用 Worker，也不得開始 Embedding／Qdrant。
- Architect 的後續建議：既有 runtime 不應取得 key／token 或呼叫 claim／finish；由單租戶、身分互斥且獨立持憑證的可信 broker 自行領用、下載、呼叫可信 Parser 啟動器、切分並以受限函式寫回。runtime 只傳工作 ID；若 broker 接受 runtime 指定的 Chunk，單純拆分資料庫角色仍不能防止繞過 Parser。此為未實作的建議，尚須與 grant／授權世代、共同鎖序及部署隔離一併設計和複審。
- Security Reviewer 前置意見認為可分拆 broker 設計；若未完成 grant／授權世代就發出真實鍵、租約或接受寫回仍屬 High。佇列／API／Parser 不得取得 broker 憑證或透過角色繼承與 `SET ROLE` 繞過權限；僅以工作 ID 喚醒已授權工作，且不得由外部指定物件、Parser 命令或結果。此處尚未實作與驗收。
- 停止紀錄：官方 Codex 額度最後查詢五小時剩餘 **37%**、每週剩餘 **15%**，已達停止新工作門檻。ADR 與測試保留未提交；未完成可信 Writer 修復、完整安全複審、正式 Migration、端到端與提交檢查。不得將本次設計或分項測試視為 M2-02 驗收通過。
- 使用者要求續作後再次查詢官方額度：五小時剩餘 **35%**、每週剩餘 **15%**。任一視窗達 ≤15% 即停止新工作，故維持暫停；未修改程式或啟用 Worker。
- 使用者隨後明確調整本次續作的額度判斷，優先依五小時視窗停止條件繼續；查詢時五小時剩餘 **34%**。本次保留既有草稿，Worker 與 0013 仍維持停用／草稿。此為本次使用者指示，未修改 repository 的通用政策。
- 續作 Broker 角色邊界草稿：新增專用 `agent_index_broker` 與可退休的登入綁定，並讓未完成授權的作業函式無條件拒絕；僅在暫存複本套用草稿的隔離 PostgreSQL 執行 Broker 專項，**5 passed、19 deselected**。原 19 項測試未刪除或停用，但目前與封閉入口不相容，不能宣稱本輪通過。草稿尚待 Sol High 獨立差異審查；grant／世代及可信 Parser 未完成，不得啟用。
- Architect 建議以資料庫管理的不可重用資料列世代與不可變 grant 防止撤權後重授 ABA；新的前向受控函式應在成功上傳的同一交易建立 grant，舊工作隔離且重播不補發。Migration 權限、所有撤權入口、序列與觸發器防護、鎖序及舊時間點還原／對帳仍須實作和獨立驗證。不得修改已發布的 0012 檔案。
- Sol High 針對 Broker 草稿指出舊登入跨租戶重綁、`SET ROLE`／`ADMIN` 與預設 ACL 的放行風險。續作已加入永久登入身分／租戶限制與角色選項檢查；隔離專項最後為 **7 passed、19 deselected**，不含正式資料及 MinIO DELETE。獨立審查確認入口仍封閉，認為登入跨租戶重綁與角色選項的靜態修訂可繼續審查；完整最終差異尚須重驗。預設 ACL 白名單與植入測試、`binding_id` 綁定租約／許可／完成、測試共用角色污染及可重跑舊原型等問題仍未完成。grant／世代、Parser、可信 Writer 與端到端仍未完成。
- 依使用者本次指示，最後查得官方五小時額度剩餘 **15%**，停止新工作；每週視窗不是本次停止判斷依據。Worker 維持停用、0013 保留草稿、所有變更未提交且未 Push；不得將本次分項測試或靜態複核解讀為 M2-02 通過。
- 本輪五小時額度恢復後續作。為保留原有租約原型，從本對話先前讀取的 SQL 紀錄還原 `0013_lease_baseline.sql.snapshot`；主代理將快照與 Migration 包裝複製至隔離暫存目錄後執行既有租約專項，**19 passed、17 deselected**。此結果只適用歷史快照，不代表目前封閉的 Broker 草稿可處理工作。
- Broker 草稿新增保守預設 ACL 拒絕與物件 ACL 白名單；首次專項為預設／既有 ACL 拒絕 **6 passed**、乾淨 Broker 邊界 **8 passed**，另測試授權清理 **2 passed**。Sol High 靜態複驗指出既有工作表 owner 可能繞過白名單；後續加入 owner／角色閉包檢查，隔離負向專項 **9 passed、27 deselected**，乾淨 Broker 專項 **8 passed、27 deselected**，此項修正待獨立重驗。grantor 的負向測試、既有來源表權限及部署後角色變更仍待驗。
- Parser 合成實驗以固定 pypdf 7.1.0 wheel 驗證單頁、多頁 Flate、CJK `ToUnicode`、xref stream、損毀及無文字，**3 passed**；另選定 syscall／ABI 負向探針 **6 passed**。Sol High 指出單看 SIGSYS 尚不能證明已抵達目標 syscall，且目前允許可執行記憶體；這些實驗未放行正式 Parser 隔離。
- 後續加入目標 syscall 前 marker、同準備步驟的正對照及 `mmap`／`mprotect` 的 `PROT_EXEC` 限制；Parser 合成實驗 **3 passed**、負向探針 **7 passed**。Sol High 唯讀複驗認為修訂消除先前測試假陽性，但不證明既有可執行映射、其他系統呼叫、固定 rootfs 或強制中止清理安全；未接入 Worker。
- Sol High 重驗 0013 ACL、owner 及當下登入角色閉包後，隔離負向案例 **15 passed**、Broker 正向 **8 passed**；檢查只反映 Migration 當下，不取代正式部署的權限稽核，須排空舊連線並處理 ADMIN OPTION／後續授權漂移。作業入口仍封閉。
- 新增 `scripts/testing/index_worker_log_safety.py`，以合成標記及一次性 PostgreSQL 測試應用程式與資料庫日誌：成功的 bound SELECT 會實際記錄陳述式、拒絕含 DETAIL、statement timeout；各事件有正向紀錄，未出現原文。獨立審查發現 client 可誤用外部資料庫的 High，已加入連線前容器、隨機資料庫名與專用目標檢查；宿主直接呼叫拒絕、隔離測試重跑通過，Sol High 靜態複驗原 High 關閉。此 guard 防止誤用，不防可自行偽造容器／旗標的管理者；提交結果不明、代理、APM、正式部署及真實 Chunk 成功寫回仍未驗。
- 2026-11-20 續作：五小時額度開始時剩餘 **99%**。Docker Desktop Linux Engine 未啟動，經啟動後於一次性 PostgreSQL 重跑日誌探針通過；新增的提交回覆遺失是實際提交成功後注入應用程式例外，並非真實網路斷線。Sol High 指出 engine 建立後可關閉遮罩或啟用 DEBUG，已改為每次操作重新檢查實際 engine；無網路容器 Worker 單元測試 **16 passed**，包含實際 engine 與 bind 變更。完整代理／APM、正式部署及查詢執行中的設定漂移仍待驗證。
- 授權世代隔離原型以一次性 PostgreSQL 執行 **19 passed**；Sol High 複驗要求補 ADMIN-only 可轉授危險角色的負向驗證，以及對已在 replica 模式的舊 backend 明確排空。該 High 修正進行中；grant 與 0012 交易、Broker／Worker 尚未接線，原型不能正式套用或放行。
- 後續隔離原型加入保守 `MEMBER` 角色閉包與非管理舊 backend 排空檢查；一次性 PostgreSQL **26 passed**，含 ADMIN-only 直接／間接角色、已設 replica 再撤權與 NOLOGIN 的舊連線。Sol High 靜態重驗先前兩項 High 已關閉、該範圍未見新 High；正式部署仍須外部維護窗口阻止新連線／改權限，且未證明備份還原或故障切換的世代不重用。
- Worker 原型每次資料庫操作前重新檢查實際 engine 的 `hide_parameters`、`echo` 與 logger DEBUG；無網路容器實測 **16 passed**。Sol High 重驗先前設定漂移 High 已關閉；查詢執行期間的日誌設定變動、代理／APM 與真實網路提交回覆遺失仍待驗。Worker 入口繼續停用。

## 2026-11-15 M2-02 安全解析（進行中）

- 起始 `main` 乾淨，本機 HEAD 與唯讀查詢的遠端 `main` 均為 `7087240a510d3bea0b68159ce41fcf2971af832d`；未執行 Push。範圍命中租戶隔離、交易與鎖、並行及復原的強制升級；Migration／約束 +2、跨模組 +2，合計 4 分。主代理 Terra Medium；前置 Architect 與 Security Reviewer 的實際回合均為 Sol High。
- 尚未完成的草稿包含索引租約、受限資料庫角色、來源驗證、pypdf 解析實驗與可重現區塊。`run_job` 仍封閉；不可將草稿 Migration 套用於正式資料庫，也不可宣稱可索引、發布或檢索。
- 隔離 PostgreSQL 專項最後一次為 17 passed、0 skipped；涵蓋領用競爭、租約接手、撤權／登入綁定競態及受限函式直接呼叫。隔離 MinIO 以合成資料測得物件讀取與部分拒絕案例；未發送物件 DELETE。PDF 容器實驗使用 pypdf 7.1.0，單頁、多頁、無文字、損毀、大小／頁數限制與逾時清理測試通過。以上各自為元件證據，非端到端驗收。
- Sol High 差異審查發現登入租戶綁定競態及錯誤訊息洩露原文的 High；修正後限定範圍靜態複驗通過。正式資料庫及代理日誌、程序生命週期、解析器隔離、真實換代、完整上傳／ACL／登入回歸與端到端交易仍待驗證。獨立審查尚未放行完整切片。
- 正在評估解析程序與監督程序的同 UID／跨工作隔離；此問題未解決前不得啟用 Worker。`waiting_fence` 不授權刪除，正式 Cleaner DELETE 仍封鎖。
- Architect 指出應使用每工作獨立容器與受信任、隔離的啟動器；Worker 不持有 Docker socket。唯讀查詢本機 Docker Desktop 的 `SecurityOptions` 僅顯示 seccomp 與 cgroup namespace，未顯示 rootless；不得把目前實驗當成專用隔離執行環境。仍需在目標部署驗證網路／憑證／跨工作隔離、資源限制、啟動器與程序強制中止後的清理，以及完整 Worker 交易。
- 替代方案初探：WSL 有 `bwrap`，但 cgroup 不可寫。合成探針以明確 user／PID／network／IPC namespace 隔離、`--disable-userns` 及 `--die-with-parent`，觀察不到宿主測試檔或父 PID、無法連宿主合成服務，並在 ready 後的一個 SIGKILL 情境確認後代退出。這不是正式 Parser 驗收；seccomp、硬性資源上限、其他中斷時點與真實 Parser 仍待驗證。Architect 要求無 cgroup 時證明 seccomp 禁止衍生程序，才能以每程序 RLIMIT 作為資源邊界。
- 後續合成探針以 `bwrap --seccomp` 載入測試 BPF，觀察列舉的 fork／clone、socket 與 namespace 系統呼叫遭拒，且硬式 `RLIMIT_AS`／`RLIMIT_CPU` 在測試程序生效。規則為預設允許，尚未排除 `io_uring` 等替代路徑；亦未驗證真實 Parser 與所有程序中止時點，不能作為安全放行證據。
- 預設終止的 syscall allowlist 實驗尚未完成：真實 pypdf 首輪在 ready 後處理單頁及壓縮多頁 PDF 時因 `SIGSYS` 結束；診斷版觀察到 `epoll_create1`。診斷版放寬的結果不可當成正式策略通過；需完成必要呼叫分析與固定執行環境、資源／清理和獨立審查後才能考慮接線。
- 後續在安裝過濾器前預載 `pypdf.filters`，不允許 `epoll_create1`，預設 `KILL_PROCESS` 下的合成單頁、Flate 壓縮多頁、損毀與無文字實驗 **2 passed**。尚缺不可變 rootfs、系統呼叫與替代 ABI 負向探針、CJK／xref 文件、各中斷窗口及正式整合。
- 為避免 `alembic upgrade head` 意外採用未驗收變更，0013 Python 與 SQL 草稿暫放於 `docs/development/drafts/m2-02/`，副檔名為 `.draft`；專項測試目前不能直接找到 Migration，後續須於隔離工作環境恢復並重驗後才考慮交付。其餘原型保留未提交，正式 Worker 入口仍封閉。
- 實驗原型的 Sol High 唯讀審查未發現 High，但未放行正式使用；實驗使用宿主 `/usr`／`/lib`，`preexec_fn` 也不適合直接用在多執行緒正式服務。原實驗測試檔已改名避免一般 pytest 自動收集。對本輪已修改與未追蹤檔案的暫存複本執行 Gitleaks，結果未發現機密；未執行 Staged Diff／提交 Hook，亦未提交或 Push。
- 主代理重跑 `python scripts/testing/run_key_registry.py`，結果依序 **9、9、10、1、22 passed**（部分分組依既有條件取消選取），未發送 MinIO DELETE；`python scripts/testing/run_m1_e2e.py` 為 **5 passed**。固定映像 digest 與 pypdf wheel 雜湊後，最小建置內容的 PDF 容器測試為 **3 passed**；這些測試不證明整合路徑已完成。

## 2026-11-16 M2-02 前置安全設計與回歸

- 保留既有未提交成果，未修改 Worker、Parser 或 0013，未啟用 Worker、正式化 Migration、提交或 Push。初評命中租戶／ACL、交易／鎖定、並行／復原強制條件；Migration／約束 +2、跨模組 +2，共 4 分。Architect 與 Security Reviewer 均完成唯讀前置審查，執行資訊可見模型 `gpt-6.1-sol`，但無實際推理強度欄位；依風險政策未能核對 High，暫停受影響的高風險實作與提交。
- 新發現：0012 完成上傳時驗證 Session，但建立索引工作時未保存該 Session；既有原型無法證明下載及寫回仍屬原授權。設計建議透過新的前向草稿在可信入隊交易保存來源 Session，缺來源者 fail closed，並依原鎖序在各處理階段重驗。Session 過期／登出及舊 Job 的處理語意須明定並驗證，不可讓 Worker 選用其他 Session。
- 前置安全審查 REQUEST CHANGES：可信寫回交易與提交時租約保護、ACL／Session 在途撤權、可信 Parser 啟動器及獨立清理、各層敏感文字日誌驗證均仍為 High 阻擋。現有測試 harness 不代表正式隔離服務，亦尚未完成 Worker → Parser → Chunk 端對端。
- 隔離環境實測：Docker Linux daemon 29.9.3／cgroup v2 可連線；`python scripts/testing/run_key_registry.py` 各分組依序 9、9、10、1、22 passed（共 51，部分依測試條件取消選取），以臨時 PostgreSQL、MinIO 與內部網路執行至 0012。`python apps/api/tests/document_index_worker_minio_runner.py` 的合成 MinIO GET、跨租戶、摘要、大小及上限檢查通過；`python scripts/testing/run_m1_e2e.py` 為 5 passed。這些是既有功能回歸，不是 M2-02 整合驗收。
- 本輪未進行 Parser SIGKILL／後代與跨工作隔離、租約提交競態、各日誌 sink 或完整端對端測試；未執行正式 Migration、Gitleaks 暫存掃描或提交 Hook。官方額度最後查詢五小時剩餘 71%、每週剩餘 21%。下一步須先取得可核對 Sol High 實際推理強度的審查證據，再實作並複審修正；Worker 持續停用，Cleaner DELETE 禁止，不進入 M2-03。

## 2026-11-16 Docker Desktop 重新確認

- 使用者重新啟動 Docker Desktop 後，`desktop-linux` context 可連線 Linux daemon 29.9.3；Ubuntu 與 docker-desktop 均為執行中的 WSL2，Ubuntu 內亦可連線，daemon 回報 cgroup v2。容器測試結束後再次確認 Windows 與 Ubuntu 連線正常；此為當下檢查，不代表長時間穩定性已驗證。
- 本輪重跑 `python -m unittest apps.api.tests.pdf_parser_container_test -v`，合成 PDF 的 3 項容器元件測試全部通過，包含單頁／多頁、錯誤及限制、一般逾時清理。這不等於跨工作隔離、強制中斷清理或 M2-02 端到端驗收；上節安全 High 阻擋仍須修復與複審。未套用 0013、啟用 Worker、提交或 Push。

## 2026-11-16 M2-02 環境復原與安全複核

- 保留所有既有原型；未修改或套用 0013、未啟用 Worker、未提交或 Push。風險命中租戶／ACL、交易／鎖定、並行／復原強制條件；Migration／約束 +2、跨模組 +2，共 4 分。Architect 與 Security Reviewer 角色進行唯讀審查；角色設定為 Sol High，但啟動事件未提供可核對的實際推理強度，正式放行證據仍待確認。
- WSL 在沙箱內回 `Wsl/E_ACCESSDENIED`，沙箱外 Ubuntu WSL2 正常執行，使用者屬於 docker 群組。Docker Desktop 原未執行，啟動後 Windows 與 Ubuntu 曾連到 29.4.2 Linux daemon，回報 cgroup v2；隨後測試期間連線再次中斷，`docker-desktop` 顯示 Stopped，Windows CLI 回報 Linux Engine named pipe 不存在，原因尚未定位。未重建 WSL、刪除資料或執行 prune。
- Compose 以合成環境變數執行 `docker compose config --quiet` 成功。既有 `pdf_parser_container_test` 使用合成資料實測：3 項中 1 項通過、2 項失敗；單頁／多頁與逾時清理因 daemon 連線中斷未通過。該測試非完整沙箱或端到端驗收，無法替代跨工作、強制中止、資源及日誌驗證。本輪未執行 PostgreSQL／MinIO 整合和 Upload／登入回歸。
- Architect 建議專用 Linux 隔離環境與受信任啟動器，評估 rootless Podman/conmon、固定映像、有限資料通道及獨立清理；受信任交易邊界需落實租約提交檢查，並明定撤權在途取消與時限。獨立 Security Reviewer 維持 REQUEST CHANGES：租約與提交競態、撤權後讀取／解析、Parser 隔離與恢復、文件原文日誌保護仍有 High 阻擋。現有容器測試已設定 `--log-driver=none`，正式啟動器仍須落實並驗證等效保護。
- 下一步先檢查 Docker Desktop 為何在啟動後停止，確保 Linux Engine 穩定；再依前置架構與安全審查完成實作、合成隔離與端到端驗證，以及具模型／推理強度證據的獨立複審。0013 維持草稿，Worker 維持停用，Cleaner DELETE 仍禁止。

## 2026-11-16 M2-02 原型盤點交接

- 本輪保留既有未提交原型與 0013 草稿；未套用 Migration、啟用 Worker、提交或 Push。風險命中租戶／ACL、交易／鎖定、並行／復原強制條件；Migration／約束 +2、跨模組 +2，共 4 分。已啟動 Architect 與獨立 Security Reviewer 角色進行唯讀審查；角色設定為 Sol High，但本輪可見啟動事件未顯示實際模型與推理強度，執行證據待確認，不能作為正式放行依據。
- 架構盤點：領用、租約 token、授權與世代檢查、解析和保留頁碼的 Chunk 均有原型；`run_job` 仍封閉。Heartbeat、受控領用迴圈、失敗與程序中斷恢復，以及完整整合尚未完成。0013 固定兩分鐘租約，完成函式檢查期限後才由呼叫端提交，跨到期提交的契約及測試待釐清。
- 安全審查為 REQUEST CHANGES：每工作隔離容器缺可信啟動器與獨立清理、固定最終映像和跨工作隔離驗證；撤權後下載／解析的控制尚未完成；租約檢查與提交間存在時間差；資料庫、代理及監控日誌的文件原文保護尚未驗證。這些上線阻擋尚未解除，不得啟用 Worker 或交付 0013。
- 本輪實際環境檢查：Docker CLI 無法連接 Docker Desktop Linux Engine named pipe；WSL 回報 `Wsl/E_ACCESSDENIED`。未執行 PostgreSQL、MinIO、容器整合或回歸測試；前一輪測試結果見上節，不能視為本輪或端到端驗收。官方額度查詢顯示五小時剩餘 96%、每週剩餘 25%。
- 下一步：恢復隔離執行環境，先完成可信啟動器與資源／跨工作／中斷清理驗證，釐清租約提交及撤權契約，修正後重跑專項與回歸，並取得可核對執行模型的獨立安全複審。0013 繼續留在草稿，`waiting_fence` 仍不授權 Cleaner DELETE。

## 2026-11-15 M2-01 安全上傳恢復

- 本機 `main` 起始乾淨，與遠端同為 `ed99d55`。該提交的 [0011 專項](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43642403140)、[通用 CI](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43642403125)及[機密掃描](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43642403106)成功。本輪未 Push。
- 初評及差異重評命中租戶／ACL、交易與鎖、前向 Migration、並行、冪等及復原。Migration／資料約束 +2，影響上傳入口、資料庫、部署相容性及 API 錯誤語意 +2，無額外未知規格 +0，共 4 分。Sol High Architect 完成前置及差異審查，Sol High Security Reviewer 獨立複驗為 **CONDITIONAL PASS**，本輪程式無 Critical／High 提交阻擋。
- `0012_upload_recovery` 持久化 attempt 與有效世代，保留 0011 外鍵、觸發器及永久墓碑。同版本原子換鍵固定版本識別、版本號、摘要及冪等鍵。完成、失敗、換鍵與索引工作登錄共用鎖序。舊版查詢原儲存鍵欄位在 I/O 前被拒。既有未完成的 0011 預約拒絕自動換鍵。
- `python scripts/testing/run_key_registry.py --pull` 在隔離 PostgreSQL／MinIO 用合成資料共 **51 passed**，依序為 9、9、10、1、22；兩次測試選擇分別執行既有資料遷移及其餘 0012 案例。實測同鍵恢復、延遲 PUT、ACL 撤銷、租戶限制、舊 SQL 拒絕、換鍵回滾、索引唯一及 6 MiB 單 PUT。COMMIT 回應不明透過三種 `Session.commit` 注入模擬，未做 0012 真實線路故障切換。未發送 MinIO DELETE。
- `python scripts/testing/run_m1_e2e.py` 以獨立 API 資料庫登入執行 Playwright，**5 passed**。 `docker compose --env-file .env.example config --quiet` 通過。新版專項與通用工作待後續 Push 確認。提交與掃描以本輪交付回報及 Git 紀錄為準。
- 正式部署仍須預演維護切換、清退舊程序和連線、撤換既有 PostgreSQL／MinIO 憑證，以及確認目標角色與故障復原。正式 Cleaner DELETE 持續封鎖。 [換鍵 ADR](../architecture/ADR-M2-01-KEY-ROTATION.md)

## 2026-11-15 M2-01 換鍵決策、隔離原型與 0011 專項 CI

- 本機乾淨的 `main` 從 `020c5d1` 快轉至 `a1ce463`，同步三份遠端文件。官方額度起始 5 小時剩 98%、每週剩 54%，未使用重設額度。
- 以 [換鍵 ADR](../architecture/ADR-M2-01-KEY-ROTATION.md) 記錄方案 B 的推薦範圍、與方案 A 的取捨及正式門檻。方案 A 適合真正新增文件版本，但仍需要前向 Migration 才能保留舊版本並退役其鍵。0011 原始 Migration 維持發布時的資料形狀與限制。
- 換鍵初評命中租戶隔離、交易、鎖、並行、冪等及復原。原型約束 +2，重要 API 或三個正式模組 +0，版本／儲存身分規格待決 +2，共 4 分。專項 CI 命中部署隔離及驗證交易／並行的審查條件；資料約束、API 與未知規格均 +0。差異重評確認正式 Migration 及應用寫入行為沒有變更，仍由 Architect 和 Security Reviewer 依實際 SQL、測試及 CI 隔離完成差異審查。
- `python scripts/testing/run_key_registry.py --rotation` 在全新 PostgreSQL 16.15、套用 0011 後執行 **14 passed**。涵蓋實際鎖等待、操作重播、錯歸屬拒絕、回滾、真實 COMMIT 回應丟失、禁止舊世代完成及索引防重。
- `python scripts/testing/run_key_registry.py --pull` 固定 digest 取得 Python、PostgreSQL、MinIO，專項結果 **9 + 9 + 11 passed，0 skipped，3 個既有棄用警告**。PDF／ACL 回歸使用 Bucket 限定的合成 MinIO 帳號，HTTP 傳輸拒送 DELETE。Workflow 位於 `.github/workflows/key-registry.yml`，遠端結果待後續 Push。
- Sol High Architect 確認原型範圍可交付。Sol High Security Reviewer 結論 **CONDITIONAL PASS**，隔離原型與專項 CI 無 Critical／High 交付阻擋。正式 B 上線仍有 High，包含目前儲存完成／失敗缺少受控的 attempt／generation 比對，以及舊程式清退、正式角色拆權與歷史發布證據待驗。提交 SHA 與掃描結果以本輪 Git 提交紀錄及交付回報為準。
- 下一切片做 attempt／世代契約、共同鎖序、部署權限與前向 Migration 的設計及隔離證明，通過獨立審查後才可將 B 列為正式實作基準。尚需寫入屏障與排空、正式租戶資料面隔離、可信 Bucket 身分、墓碑還原及故障切換、刪除授權及對帳。舊鍵仍處於 `waiting_fence`，正式 Cleaner DELETE 持續封鎖。

## 2026-11-14 Migration 0011 獨立程式碼檢查與後續決策

- 遠端 `main` 已含本機原始交付 Commit `020c5d1aabfda096a753298b5acff878cc041fc6`；Migration `0011`、對應測試與設計文件已可讀取。此處記錄文件審查結論，不宣稱重新執行本機 PostgreSQL／MinIO 隔離測試。
- 已確認 `protect_document_version_identity` Trigger 禁止修改 `document_versions.storage_key`；目前設計文件的「同一版本換鍵」路徑與此不可變條件衝突。下一步先比較「建立新 Document Version」與「受控原子換鍵」兩種方案，以 ADR 決定後才進入實作；禁止直接移除 Trigger、停用約束或建立正式 DELETE 入口。
- 下一階段第一任務：由 Sol High Architect 設計並以隔離 PostgreSQL 原型測試兩方案，獨立 Security Reviewer 驗證外鍵、世代、共同鎖序、冪等、索引／ACL／發布相容性及失敗回滾。原型只允許合成資料，不可操作正式資料或 MinIO DELETE。
- 建議建立 GitHub Actions 的 `0011` 專項 CI：空庫與 0010 升級、永久退役／複合外鍵／並行測試，以及無 DELETE 的 PDF 上傳／ACL 回歸。目前 **CI 專項尚未建立**；原 Commit 的通用建置結果不得視為 0011 專項驗收。
- 正式 Cleaner DELETE 繼續封鎖，`waiting_fence` 不能當刪除授權；舊 PUT 寫入排空、部署角色與租戶資料面隔離、墓碑備份還原／故障切換、正式鎖序與恢復證據仍待完成。下階段交付 ADR、隔離測試報告、CI 設計與獨立審查結果，不自動 Git Push。

## 2026-11-14 M2-01 正式鍵登錄資料庫基礎

- 本輪續接 `a52a45d` 的未提交草稿。初評與差異重評均命中租戶隔離、交易、鎖、並行及高風險 Migration 強制條件；Migration／資料約束 +2、重要 API 或三個業務模組 +0、規格不明 +0，合計 2 分。主代理為 Terra Medium，Architect 與 Security Reviewer 的實際執行回合 `01a1da97-936b-7ff2-822e-a8929fb9b542`、`01a1da9a-9f54-7331-bf88-b69e4cab5dd2` 核對為 Sol High；Security Reviewer 對 RLS 修正重驗回合 `01a1da9f-14d7-7bc0-91be-23c481c09160` 亦為 Sol High，結論為 CONDITIONAL PASS，未發現 Critical／High。主代理依完整差異檢查註解、約束與測試。
- `0011_document_key_registry` 建立永久鍵登錄、完整 owner／generation／live 複合外鍵、單向退役及禁止刪除／復活；既有版本插入由觸發器同交易登錄，版本儲存身分暫不可變更。舊資料不相容、舊墓碑表明確 ACL／RLS 或擁有者不同時安全拒絕升級；一律拒絕 downgrade。並未實作換鍵服務或 Cleaner。
- 實際執行 `python scripts/testing/run_key_registry.py`：一次性 PostgreSQL 的舊版 0010 測試 **9 passed**，既有資料升級與拒絕案例 **9 passed**；空庫升級至 0011 後的完整 Python、PostgreSQL、Redis 與無 DELETE PDF／ACL 回歸 **68 passed、23 skipped、20 warnings**。跳過項含只適用 0010 的案例、需專用舊版資料庫的升級測試，以及會發送 MinIO DELETE 的舊整合案例；舊版案例與升級測試已在前述隔離資料庫另行執行。警告為既有棄用提示。測試 MinIO 是一次性 tmpfs 與合成 root 憑證，不證明正式租戶資料面隔離；未執行 MinIO DELETE。
- 備份／還原演練、正式服務角色拆分與實際部署權限仍未驗證；舊時間點還原須隔離寫入並對帳全部永久鍵。正式 Cleaner DELETE 仍須可靠排空舊 PUT、正式資料面隔離、完整輪替鎖序、故障恢復與獨立審查；`waiting_fence` 不代表刪除授權。本輪未 Push，提交 SHA 與掃描結果以 Git 紀錄及本輪交付為準。

## 2026-11-13 M2-01 正式鍵登錄（暫停紀錄）

- 範圍為 PostgreSQL Registry、Migration 與測試，不授權 MinIO DELETE。初評命中租戶隔離、交易、鎖、並行及高風險 Migration 強制條件；Migration／資料約束 +2、重要 API 或三個模組 +0、規格不明 +0，合計 2 分。主代理為 Terra Medium；Architect 與 Security Reviewer 的執行紀錄分別確認 Sol High。
- 未追蹤草稿 `0011_document_key_registry.py` 與 `test_document_key_registry_postgres.py` 尚未完成審查，不可部署或提交。空白隔離 PostgreSQL 升級至 0011 成功；初版資料庫測試 6 passed，惟其後 Migration 增加 search_path 與 row_security 設定，必須重跑。首次測試因映像缺少 pytest 未執行；以一次性容器安裝既有開發依賴後重跑，無 MinIO 操作。
- 安全審查發現 READ COMMITTED 舊快照、版本身分變更、trigger 執行權限與 schema 遮蔽風險；草稿已修改，最終差異及新增修改仍須獨立重驗。既有資料升級及拒絕不合規資料、SET CONSTRAINTS IMMEDIATE、非 owner 角色、無 DELETE 的 PDF／ACL 回歸、備份還原條件、完整掃描與 Hook 皆未完成。不得宣稱 Registry 已驗收。
- 正式 Cleaner DELETE 仍封鎖；需可靠排空舊寫入、實際租戶資料面隔離、正式角色拆權、完整鍵墓碑備份／復原及受控鎖序與故障恢復證據。禁止將 waiting_fence 視為刪除授權。

## 2026-11-13 M2-01 儲存安全性實證

- 範圍與差異限 `scripts/testing/storage_safety` 的五個隔離測試原型及兩份紀錄。初評及差異重評共 2 分（隔離約束原型 +2、正式模組與 API +0、規格不明或難重現 +0），命中跨系統一致性、交易鎖、租戶隔離、並行、冪等、復原及刪除的強制升級條件。主代理執行實驗，Architect 與 Security Reviewer 以核對過的 Sol High 回合完成審查。
- `python scripts/testing/storage_safety/run.py` 與 `python scripts/testing/storage_safety/run.py --followup` 均退出 0。隔離 PostgreSQL 16.15 驗證 live key 外鍵、永久退役、換鍵原子性、競態、同 ID 重試、真實 COMMIT 回應截斷、程序中止與安全降版。隔離 MinIO 驗證平面與版本化 Bucket 的晚到 PUT、DELETE 後重建、不同世代鍵隔離、程序中斷，以及非 Root 分前綴帳號的跨租戶拒絕。Gitleaks 8.30.1 的本機 Hook 回歸測試 6 項通過。
- 獨立安全審查 **CONDITIONAL PASS**，允許提交隔離原型及證據。原型降版已將 guard 與 DROP 合併為單一 SQL 命令並重驗。實驗邊界、測試錯誤、實際鍵與 Version ID、尚待驗證項目及放行條件見[儲存安全性實證](../testing/M2-01-STORAGE-SAFETY-PROOF.md)。提交 SHA 以本節的 Git 紀錄為準。
- 本輪到此停止。工作保持 `waiting_fence`，正式 Cleaner DELETE 須待可靠排空、實際授權與資料面隔離、正式 Migration／完整鎖序及故障還原證據。

## 2026-11-13 M2-01 第三切片安全設計

- 範圍：僅設計及測試規格，未修改業務程式、操作 PostgreSQL／MinIO 或執行刪除。初評及文件差異重評均命中租戶隔離、安全架構、跨系統一致性、交易鎖、並行、冪等與復原強制條件；本輪未修改 migration／約束 +0、未修改 API 或三個程式模組 +0、需求明確 +0，合計 0 分，仍強制升級。主代理整合；Architect 前置設計及 Security Reviewer 獨立設計審查與修訂重驗均為唯讀。
- 執行證據：Architect 子代理 `01a1d4b4-3930-7202-b920-4c8b69229c52` 實際回合 `01a1d4b4-3a3d-7e63-b3b1-a6ccdb723bdf`、Security Reviewer 子代理 `01a1d4b6-6f4d-7450-b058-b3605ffa8ed3` 實際回合 `01a1d4b6-704e-75f1-b1cc-1900f6b35994` 的執行紀錄皆為 `gpt-6.1-sol`／`high`。Security Reviewer 結論 **CONDITIONAL PASS**；未發現 Critical，但在途 PUT 排空、永久墓碑與 storage incarnation 的故障存續、DB 約束與資料面租戶隔離仍為 High 放行阻礙。
- 測試：本輪為靜態設計審查，未執行隔離 PostgreSQL、MinIO、實際網路中斷或完整 Alembic 並行驗證；文件的 12 類案例及附加案例均為待執行規格。既有結果見獨立驗證報告，不重稱為本輪測試。
- 本輪檔案：清理架構設計與本進度紀錄。提交識別、Gitleaks、Hook 與最終工作樹狀態以本輪實際結果及 Git 紀錄為準；未 Push。官方額度起始五小時剩餘 74%、每週剩餘 68%。
- 下一步：先設計並在隔離環境證明有效寫入排空及租戶資料面隔離，驗證具體 DDL、鎖序、故障恢復及完整 downgrade，並重新取得獨立高風險審查；上述條件未解除前不得開始正式刪除實作。

## 2026-11-13 M2-01 第二切片獨立複驗

- 獨立 Security Reviewer 與 Architect 均依實際回合紀錄確認為 GPT-6.1 Sol High，唯讀審查上傳、退役鍵、預覽、0010、鎖序及第三切片邊界；結論為 CONDITIONAL PASS，未發現第二切片唯讀功能的阻擋缺陷。
- 沿用前輪隔離環境的 26 項回歸、2 項 PostgreSQL 邊界測試及 6 項 Hook 測試結果，本輪審查未重跑；完整 Alembic 並行降版、真實網路中斷及 Cleaner／Uploader 交錯仍待驗。退役鍵仍可被有效版本引用，降版與預覽存在未重現的潛在反向鎖序；不得據此授權實際刪除或正式降版。
- 本輪修改獨立報告及本進度紀錄，保留既有新增並行測試與 Hook 行尾差異；提交與掃描狀態以 Git 紀錄及最終交接為準。未 Push。

## 2026-11-13 M2-01 退役鍵預覽（agy 接手驗證完成）

- agy 接手後核對 `HANDOFF.md` 與 Git 狀態（基準 HEAD `9fa837b`，三個未追蹤第二切片檔案完整保留），在隔離 tmpfs PostgreSQL 與 MinIO（合成資料）完成修正後驗證：
  - `alembic upgrade head` 套用至 `0010_document_retired_keys` 成功；`alembic downgrade 0010_document_retired_keys:0009_document_index_jobs --sql` 產出離線 SQL 明確包含 `BEGIN;`、`LOCK TABLE document_upload_retired_keys IN ACCESS EXCLUSIVE MODE;`、`DO $$ ... RAISE EXCEPTION ... $$` 與 `COMMIT;`。
  - 修正後重跑第二切片與文件／ACL 六個測試檔（`test_document_cleanup_preview_postgres.py`、`test_documents_postgres.py`、`test_document_api_postgres.py`、`test_document_list_postgres.py`、`test_document_status_postgres.py`、`test_document_upload_state_postgres.py`）：**12 passed, 1 warning**。
  - 並行與鎖定驗證（2 項隔離並行案例全數通過）：(1) Session 2 先插入退役鍵未提交時，Session 1 執行 `downgrade()` 會被 `ACCESS EXCLUSIVE` 鎖阻塞，待 Session 2 提交後立即拋出「退役鍵紀錄非空」並保留資料表與紀錄；(2) Uploader 持有 `FOR UPDATE` 鎖定版本期間，Cleaner 唯讀預覽 `preview_upload_cleanup` 不阻塞，且 Uploader 完成上傳寫入 `stored` 與 `document_index_jobs` 後，預覽立即排除該版本。
  - 全套文件／上傳／ACL／儲存回歸測試（12 個測試檔於乾淨 tmpfs PostgreSQL + MinIO）：**35 passed, 1 warning**。
- 獨立 Security Review（`research` 子代理高推理模型唯讀審查）：判定**通過（Pass with Recommendations）**，無 Critical 阻擋項。另於 PostgreSQL 16 實測 `E'abc\n' ~ '^abc$'` 回傳 `false`，確認預設 ARE 模式不會誤納末尾換行符。審查所提「`complete_document_upload` 防範已退役鍵復活」、「Cleaner 刪除前須在 `FOR UPDATE` 下重驗資格並寫入退役鍵」與「`document_versions(storage_key)` 索引」已列為第三階段設計必納項目。
- 本切片於通過 Gitleaks 8.30.1 暫存區掃描與 `.githooks/pre-commit` Hook 檢查後建立正體中文 Commit（SHA 以 Git 紀錄為準），未 Push。退役鍵實際切換、延遲 PUT／DELETE 對帳與可控孤兒清理待第三階段實作。

## 2026-11-13 M2-01 上傳失敗狀態（第一切片已提交）

- 實作差異已加入 `complete_document_upload`：MinIO 寫入後只有重新讀取明確回報 `NoSuchKey` 時才將仍在版本鎖下的 `pending_upload`／`failed` 記為 `failed`；內容不符或讀取結果不明時保留原狀。`stored` 不會降級；資料庫提交結果不明會回 503，供同鍵重試重新讀取與對帳。`failed` 代表本次未確認成功且可重試，先前逾時的 PUT 仍可能晚到，故不是物件不存在的證明或清理授權。
- 初評命中 PostgreSQL／MinIO 一致性、交易鎖、並行、冪等、復原及 Tenant／ACL 安全強制升級條件。加分為：無 Migration／資料約束 +0；在既有 503 契約內調整，未達影響至少三個模組的標準 +0；規格已有設計且非難重現錯誤 +0，合計 0 分但因強制條件升級。實作後依 Diff 重評，仍命中相同強制條件、加分 0 分。Architect 前置設計與 Security Reviewer Sol High 獨立差異審查均已完成；主代理 Code Review 已完成，未發現阻擋缺陷。Explorer 使用 GPT-6 Luna Low 完成唯讀追蹤。實際物件刪除仍須另行設計實作及獨立審查。
- 在隔離 PostgreSQL／MinIO 容器（資料使用 tmpfs、合成測試資料、MinIO 測試應用帳號非 Root）套用 `alembic upgrade head` 至 `0009_document_index_jobs` 成功；兩個上傳測試檔共 **12 passed、1 warning**。首次收集測試因環境缺少 `python-multipart` 相依而失敗；改以目前 `requirements-dev.txt` 安裝測試相依後重跑通過。容器與測試資料已清理。
- 另以隔離環境執行 PDF 上傳 API、ACL 與物件儲存回歸，共九個測試檔 **19 passed、1 warning**；未改動測試以放寬授權條件。此結果與前述兩個上傳測試檔分開記錄。
- 測試涵蓋寫入失敗後同鍵恢復、`stored` 不降級、索引工作唯一性及提交結果不明。提交回應遺失由包裝 `Session.commit` 的故障注入模擬，並非真正資料庫連線中斷；因此不宣稱已驗證實際斷線後由全新連線重試。Security Reviewer 依 GPT-6.1 Sol High 執行紀錄完成差異審查，未發現阻擋缺陷；`failed` 仍可能遇到晚到的 MinIO PUT，禁止 Cleaner 僅依此狀態刪除。
- 第一切片 Gitleaks 暫存掃描及提交 Hook 均掃描 7 個檔案通過；中文 Commit 為 `7c61e1444a0d4b3275ffbdfc4606c0b963375419`，未 Push。孤兒清理、退役鍵切換、延遲 PUT／DELETE 對帳及 Cleaner 並行仍未實作或驗收。

## 2026-11-13 強制風險評分與模型分流

- `AGENTS.md` 定義任務初評、實作後依 Git Diff 重評、強制條件與 4 分升級門檻。Architect、Security Reviewer 依分流做設計、審查或修正重驗；Implementer、Tester 將新風險交回主代理。只有執行紀錄確認 Sol High 且審查完成，才能記為已審。
- 依 [OpenAI 子代理文件](https://learn.chatgpt.com/docs/agent-configuration/subagents)使用專案指令與自訂角色的 `developer_instructions`、`model`、`model_reasoning_effort`。Python 3.12 `tomllib` 核對七個 TOML；Desktop 內建執行檔與獨立 CLI 的 `app-server --strict-config --print-startup-config` 均成功。Desktop 內建 App Server 新對話仍採 Terra Medium，並行上限為 2。
- 新開唯讀對話以九個合成案例核對風險分流，九案結果符合預期，涵蓋 0 分強制升級、4 分升級、同列只計一次、實作後新風險、模型待驗、重大問題重驗及雙角色審查。測試只驗證分流判定，本輪未實際委派 Sol 審查。未執行 M2 業務測試；本輪僅調整開發規範，提交識別見 Git 紀錄。

## 2026-11-13 Codex Desktop 多代理調度

- 新增 `.codex/config.toml` 及 `.codex/agents/` 下六個自訂角色，`AGENTS.md` 定義自動分工、高風險 Sol High 審查與主代理的測試、機密掃描及提交責任。專案預設 GPT-6.1 Terra Medium，每個對話最多同時開啟兩個子代理。
- 本機版本為 Codex Desktop `26.1106.6628.0`，內建執行檔 `0.167.0-alpha.4.1`，獨立 CLI `0.167.1`。Python 3.12 `tomllib` 通過七個設定檔的解析、角色欄位及模型／強度檢查。兩個執行檔的 `app-server --strict-config --print-startup-config` 均成功；Desktop 內建 App Server 的 `config/read` 讀到專案預設與並行上限，`model/list` 列出三組指定模型及強度，`thread/start` 在未指定模型時採用 Terra Medium。
- 專案需受信任才會載入設定。已開啟的對話可能保留舊設定，請用專案新對話核對。Desktop 介面若帶入其他模型或推理強度，在輸入框下方選 GPT-6.1 Terra／Medium。子代理繼承主對話的沙箱與核准權限，角色的唯讀要求由指令約束；工具層級唯讀由主對話權限設定。依據 [OpenAI 子代理文件](https://learn.chatgpt.com/docs/agent-configuration/subagents)、[設定優先順序](https://learn.chatgpt.com/docs/config-file/config-basic)及[模型文件](https://learn.chatgpt.com/docs/models)。
- 暫存唯讀 App Server 對話以 `never` 核准策略執行。六個角色均完成，`subAgentActivity` 啟動事件確認 Explorer／Docs 為 Luna Low、Implementer／Tester 為 Terra Medium、Architect／Security Reviewer 為 Sol High。測試分批執行，每批最多兩個。
- Explorer 追蹤 PDF 上傳入口及 MinIO 寫入點。Tester 獨立執行 `git diff --check -- AGENTS.md`，退出碼 0；子代理啟動 Python 遭拒，七個 TOML 的解析由主代理驗證。Architect 核對版本發布不變條件，提出儲存成功而資料庫提交失敗時保留舊發布版本的測試情境。Docs、Implementer、Security Reviewer 完成調度規則、預設模型及權限繼承的唯讀檢查。
- Desktop 圖形介面的新對話模型選擇優先順序、超過並行上限的拒絕行為及寫入權限未實測。未取得可按模型歸屬的用量統計。提交識別見本節的 Git 紀錄。

## 2026-11-13 工作階段撤銷時差回歸

- 上傳整合回歸發現 PostgreSQL 拒絕早於工作階段建立時間的撤銷時間。以可控 30 秒差重現；登出和全域停權在同一筆 SQL 更新保留建立時間下限，原憑證撤銷後回 401。SQLite 測試表補上與 PostgreSQL Migration 相符的建立時間欄位。
- 隔離 PostgreSQL／MinIO／Redis 套用 `alembic upgrade head`，執行 `python -m pytest -q tests`，結果 **61 passed、19 個棄用警告**。容器已清理。瀏覽器 E2E 與本輪遠端 CI 尚待驗；歷史瀏覽器登出 500 缺少原始例外，仍持續追蹤。提交識別見 Git 紀錄。

## 2026-11-13 M2 PDF 上傳 API

- `POST /api/v1/documents` 先驗證工作階段、租戶及角色，再計量並解析 multipart，沿用 PDF 檔頭與摘要檢查、資料庫預約、MinIO 對帳及工作登錄。完成交易重驗並鎖住建立者 ACL，MinIO 傳輸設短逾時並停用自動重試。202 回傳文件及版本識別，版本保留未發布。
- 隔離 tmpfs PostgreSQL／MinIO 執行 `alembic upgrade head` 到 `0009_document_index_jobs`，再執行 `python -m pytest -q tests`，結果 **59 passed、1 failed、1 skipped**。上傳契約、HTTP 上傳／重試／ACL 撤銷與儲存對帳均通過；登出回歸在 `ck_sessions_revoked_after_creation` 失敗，Redis 整合未啟用。容器已清理。 `python -m pip_audit -r apps/api/requirements-dev.txt` 未發現已知漏洞。
- MinIO 測試使用隔離服務的合成管理憑證；實際受限帳號與 Bucket 政策、並行請求及瀏覽器驗收仍待驗。遠端起始 `808dd5d` 的建置與機密掃描成功，本次變更的遠端 CI 待驗。提交識別見 Git 紀錄。

## 2026-11-13 M2 上傳交易模組可維護性

- 依新版 `AGENTS.md` 的註解規範，針對目前開發的 `document_uploads.py` 補明 PostgreSQL／MinIO 無共同交易、預約與完成函式的前置條件、副作用、冪等重試及失敗語意。抽出共用的 PDF 完整性檢查與 User／Tenant／Membership 鎖定，避免兩條流程的授權規則日後分歧；未變更資料表或對外 API。
- 一次性 tmpfs PostgreSQL／MinIO 從空白 Migration 後重跑上傳預約及完成整合測試 **2 passed**；容器與網路已清理。此項沒有補齊全部既有程式註解，範圍限正在修改的高風險模組。
- 本項在 `93f327d` 後進行，未 Push；提交 SHA 以 Git 紀錄為準。

## 2026-11-13 M2 索引工作持久登錄

- `0009_document_index_jobs` 為每個文件版本建立租戶隔離、唯一的索引工作紀錄。`complete_document_upload` 在已核對 MinIO 內容後，同筆 PostgreSQL 交易更新 `storage_status = stored` 並新增 `pending` 工作；同鍵重試使用唯一約束避免重複，寫入前失敗不登錄工作。
- 一次性 tmpfs PostgreSQL／MinIO 從空白套用 Alembic 至 `0009_document_index_jobs`，執行上傳完成、預約與狀態整合測試 **3 passed、1 個既有棄用警告**；容器和網路已清理。同步 Schema 與 RAG 索引分離 ADR。Redis／Celery Worker、索引重試與 `ready` 發布仍未實作，不能宣稱索引或 RAG-T01 驗收通過。
- 本項在 `bf93829` 後進行，未 Push；提交 SHA 以 Git 紀錄為準。

## 2026-11-13 M2 私有文件儲存連線設定

- 新增可選的 MinIO Endpoint、受限應用憑證、Bucket 與 TLS 設定。API 只在設定齊全時建立 Client；明文連線僅允許 Compose 內部 `minio` 或本機位址。`docker-compose.yml` 將文件儲存設定傳給 API，但不重用 MinIO Root 憑證；`.env.example` 留空應用憑證並註明須另外建立僅限私有 `documents` Bucket 的權限。
- 合成設定單元測試驗證缺少憑證拒絕、外部明文端點拒絕及內部端點接受，結果 **3 passed**；`docker compose config --quiet` 通過。尚未建立或檢查實際 Bucket 與應用憑證，也未對外開放上傳 API；目前缺少設定時功能維持關閉。
- 本項在 `972ee0f` 後進行，未 Push；提交 SHA 以 Git 紀錄為準。歷史登出 500 無新證據，未增加重現策略。

## 2026-11-13 M2 文件狀態查詢

- 與遠端 `main` 分岔時安全合併 `bd5dad9` 的 `AGENTS.md` 程式碼註解規範，中文 Merge Commit 為 `bd11be2`；本機既有兩筆 Commit 與未提交端點改動均保留，未改寫歷史。依新版規範，正在修改的文件查詢模組補上 Tenant／ACL、游標及狀態回應的設計說明。
- 新增 `GET /api/v1/documents/{document_id}/status`，以同一筆 SQL 查詢重驗目前成員、角色與 ACL 並讀取最新版本，避免沿用舊 Tenant Context 洩漏狀態；回傳已選版本號與最新版本的儲存／索引狀態。單筆、列表與狀態共用相同授權 SQL 條件，防止日後規則分歧。沒有版本時回 `null`，不回傳原文或物件鍵。同步 OpenAPI Contract Test、PostgreSQL 整合測試與 API 契約文件。隔離 PostgreSQL 的狀態、撤權、單筆／列表與契約測試 **4 passed、1 個既有棄用警告**；容器已清理。提交 SHA 見本輪 Git 紀錄；未 Push。
- 此端點只提供狀態查詢；上傳 API、索引排程與端對端文件流程仍未完成。歷史登出 500 無新證據，維持未重現／保留追蹤。

## 2026-11-13 M2 上傳物件寫入與狀態對帳

- 新增內部 `complete_document_upload`：再次確認 User／Tenant／Membership 與 `document.upload` 權限，鎖定指定版本，在持有版本鎖期間核對 MinIO 物件；找不到才寫入，寫入回應不明時再讀回比對大小與 SHA256，確認後才將 `storage_status` 改為 `stored`。已標記儲存完成卻缺少物件時明確報錯，不誤報成功。
- 以一次性 tmpfs PostgreSQL 與 MinIO 實測正常寫入、重試、寫入後回應遺失、寫入前失敗、角色降權及物件遺失；加上預約與角色政策回歸共 **8 passed**。合成資料位於隔離環境，容器及網路已清理，未使用 `down -v`。
- 尚未提供 API、Bucket 正式設定、文件解析／索引任務或孤兒物件定期清理。外部儲存 I/O 期間持有資料庫鎖，需在 API 整合時設定短逾時與受控重試；資料庫提交結果不明時可透過相同冪等鍵再次核對。此項不代表完整文件上傳驗收。
- 本項在 `7a9c333` 後進行，未 Push；提交 SHA 以 Git 紀錄為準。

## 2026-11-13 M2 文件上傳預約交易

- 新增內部服務 `reserve_document_upload`，在 PostgreSQL 交易中重驗 User／Tenant／Membership 狀態與 `document.upload` 角色權限，按租戶及冪等鍵取得交易鎖，再建立文件、版本及建立者專屬 ACL。相同建立者、標題與 SHA256 重試回傳原預約；衝突請求拒絕。`viewer` 無上傳權限。此項尚未寫入 MinIO 或開放 API。
- 在一次性 tmpfs PostgreSQL 從空白套用 Alembic 至 `0008_document_user_acl`，執行預約、上傳狀態、文件 ACL 讀取及角色政策測試：**10 passed、1 個既有棄用警告**。隔離容器以 `docker compose down` 清理，沒有刪除 Volume。未執行並行請求壓力測試；資料庫唯一約束仍是並行重複鍵的最後防線。
- 上傳前準備資料重新核對大小、檔頭與 SHA256；未完成 MinIO 寫入、補償與索引排程之前，不應將預約視為已完成上傳，也不應暴露端點。歷史登出 500 無新證據，維持未重現／保留追蹤。
- 起始本機與 `origin/main` 同為 `bdc7f80`，工作目錄乾淨；官方額度開始時 5 小時剩餘 52%、每週剩餘 93%。本項未 Push；提交 SHA 以 Git 紀錄為準。
## 2026-11-13 重新整理後恢復登入

- 影響為已登入使用者重新整理後失去工作區狀態，需重新輸入帳密。修正前以隔離 Playwright 重現，登入與選擇租戶成功，重新整理後找不到工作區。原因是 React 記憶體中的 JWT 與狀態被清空，啟動時也未向後端驗證。退出條件為 Chromium 可恢復工作區與目前租戶，過期或登出後回到登入畫面，且通過既有授權回歸。
- `auth.py` 新增瀏覽器登入端點，將原 15 分鐘 JWT 放入 HttpOnly、Secure、SameSite=Strict Cookie，沿用資料庫驗證與撤銷。前端在 `api.ts`、`main.tsx` 依 `/auth/me` 恢復身分，從 `tenants.py`、`role_policy.py` 取得重驗的租戶與角色權限。分頁僅保存租戶選擇，API 持續檢查目前成員資格及資源授權。
- `python scripts/testing/run_m1_e2e.py` 修正前 3 通過、2 失敗，修正後 **5 通過**。涵蓋登入、重新整理後身分與租戶、登出後無法恢復、跨租戶拒絕，以及模擬 503 可重試和 401 回到登入。一次性 PostgreSQL、Redis、MinIO 套用至 `0009_document_index_jobs`，`pytest -q -p no:cacheprovider` **53 通過、17 則相依套件棄用警告**，直接驗證資料庫工作階段到期、Cookie 登出撤銷及角色降權後的即時權限。`npm run build` 通過。
- 正式部署依 [ADR 0006](../adr/0006-browser-session-cookie.md) 使用同來源 HTTPS。本輪瀏覽器以本機 loopback 驗證，正式 HTTPS 代理尚未驗證。期限仍為 15 分鐘，過期需登入。歷史登出 500 依既有紀錄追蹤。提交 SHA 以本輪 Git 紀錄為準，下一項依本檔 M2 工作清單。
- 驗證缺失：提交 `2f81a51` 的 Chromium 測試只涵蓋新建的隔離環境，未從使用者實際操作的 `http://127.0.0.1:5173/` 驗證登入與重新整理。使用者回報 F5 仍登出後，確認該入口仍提供舊前端，且後端未提供 `/auth/session`。重建本機 Web／API 後，已從該網址確認新版前端與登入端點可達，實際登入後重新整理仍待在該入口驗證。後續前端變更須依 `AGENTS.md` 在使用者實際入口以瀏覽器驗證受影響流程，並回報測試環境與未驗項目。

## 2026-11-13 M2 單一使用者文件授權

- `0008_document_user_acl` 新增 `(tenant_id, document_id, user_id)` 授權表，複合外鍵同時約束文件與租戶成員資格；撤銷成員資格會連動刪除授權。文件單筆與列表查詢允許符合角色 ACL 或指定使用者 ACL 的目前成員，避免未來上傳時因建立者角色而自動讓所有同角色成員讀取。
- 一次性 tmpfs PostgreSQL 從空白套用 Alembic 至 `0008_document_user_acl` 成功；文件相關整合測試 **4 passed、1 個既有棄用警告**，驗證同租戶同角色的另一位使用者無法單筆讀取或在列表看見私有文件，且撤銷成員資格後授權列連動移除。容器已清理；此項尚未提供 ACL 管理 API 或對外上傳。
- 本項在 `8b3aed3` 後進行，未 Push；提交 SHA 以 Git 紀錄為準。

## 2026-11-13 M2 PDF 交易前準備

- 新增 `prepare_pdf`：在建立資料庫上傳紀錄前限制 PDF 大小、檢查檔頭並計算 SHA256；`store_prepared_pdf` 使用預留物件鍵寫入，且重新核對準備資料的大小、檔頭與摘要。原本的 `store_pdf` 保持可用，改由這兩步組成。
- 一次性 tmpfs MinIO 整合測試涵蓋準備、儲存、偽造摘要拒絕與既有介面，結果 **1 passed**；容器與隔離網路已清理。資料庫上傳交易、冪等重試與對外 API 尚未實作；PDF 檔頭檢查並非惡意檔掃描。
- 本項在 `4c6fabb` 後進行，未 Push；提交 SHA 以 Git 紀錄為準。

## 2026-11-13 M2 MinIO 寫入結果對帳

- 新增 `verify_stored_pdf`：先核對租戶／文件／版本物件鍵，再從 MinIO 讀回，依預期大小與 SHA256 確認內容；找不到物件回傳 `False`，內容不符或其他儲存錯誤則拒絕或向上傳遞，所有回應連線均關閉。最多讀取允許的 PDF 大小再加 1 byte，避免對帳時無界讀取。
- 一次性 tmpfs MinIO 整合測試涵蓋成功、缺失、摘要不符、跨版本鍵與既有格式／大小限制，結果 **1 passed**；容器與隔離網路已清理。這只是後續上傳交易的對帳元件，尚未接入資料庫狀態更新或對外 API，也不能解決同鍵並行覆寫競態。
- 本項在 `b419db3` 後進行，未 Push；提交 SHA 以 Git 紀錄為準。

## 2026-11-13 M2 預留原始文件物件鍵

- `reserve_pdf_key` 可在建立資料庫上傳紀錄前產生伺服器控制的租戶／文件／版本物件鍵；`store_pdf` 可使用該鍵寫入 MinIO，並拒絕與版本不符、空白或不符合 UUID 格式的鍵。既有未提供預留鍵的呼叫方式仍可用。
- 一次性 tmpfs MinIO 的 PDF 寫入、讀回、大小／格式拒絕及預留鍵驗證整合測試 **1 passed**；測試容器與隔離網路已清理。此元件尚不處理同鍵重試時的物件對帳或覆寫競態；後續上傳流程須先查詢 MinIO 狀態並決定補償策略，且不可把預留鍵作為對外輸入。
- 本項在 `2f8d00b` 後進行，未 Push；提交 SHA 以 Git 紀錄為準。

## 2026-11-13 M2 文件上傳狀態前置工作

- 新增 `0007_document_upload_state`：文件版本預設 `pending_upload`，可轉為 `stored` 或 `failed`；可選 UUID 冪等鍵在同租戶內唯一。既有版本保守地標為 `pending_upload`，不得推定 MinIO 物件已存在。此項只建立資料庫約束，尚無對外上傳 API 或自動補償流程。
- 在一次性 tmpfs PostgreSQL 從空白套用 Alembic 至 `0007_document_upload_state` 成功；安裝隔離容器的測試相依套件後，執行上傳狀態、既有文件跨租戶約束及 ACL 讀取整合測試，結果 **4 passed、1 個既有棄用警告**。第一次測試容器缺少 `pytest` 而未能執行，已修正測試環境；容器用 `docker compose down` 清理，沒有刪除 Volume。
- 後續上傳流程須明確預留物件鍵，對 MinIO 不確定結果先查詢物件，再更新儲存狀態；冪等鍵重用時需核對請求內容，不能僅依唯一約束回傳成功。發布版本仍須驗證儲存與索引就緒，目前資料庫尚未強制此條件。本輪未新增登出 500 重現策略，狀態仍為未重現／保留追蹤。
- 本項在本機 `main` 的 `a836ce6` 後進行，未 Push；提交 SHA 以 Git 紀錄為準。

## 2026-11-13 M2 文件列表與有界歷史問題處置

- 起始本機與 GitHub `main` 同為 `7ef7248`，工作目錄乾淨。該版本的 Python、dotnet、frontend、compose、e2e 與 Gitleaks CI 均成功；官方額度開始時 5 小時剩餘 85%、每週剩餘 98%。
- Playwright MCP 已在現有前端驗證合成錯誤帳密的登入請求回 401、頁面顯示預期錯誤且未進入工作空間；在以目前原始碼建置的獨立 tmpfs Compose 環境，未登入讀取 `/api/v1/documents/{id}` 回 401。該隔離環境已用 `docker compose down` 清理，沒有使用 `down -v`。尚無文件上傳 UI，未執行 M2 已登入的瀏覽器流程；API 授權由 PostgreSQL 整合測試驗證。
- 歷史登出 500 狀態為 **Unreproduced / Tracked（未重現／持續追蹤）**。本輪未增加登出重現策略；既有重現結果、可能的 Session／交易影響與重新列為 Blocker 條件見[獨立追蹤紀錄](issues/LOGOUT-500.md)。目前沒有新 CI 錯誤或可重現證據，不重啟調查，也不宣稱已修復。
- 文件列表 `GET /api/v1/documents` 以目前租戶成員資格、文件 ACL 及未刪除狀態篩選，依 UUID 遞增分頁，每頁最多 50 筆。新 OpenAPI 契約測試先因缺少端點而失敗；實作後在新建 tmpfs PostgreSQL 從空白套用 Alembic 至 `0006_documents`，執行列表、單筆讀取及身分驗證測試 **9 passed、8 warnings**。跨租戶與無 ACL 的資料不會出現在項目或游標中。此項提交 SHA 以本輪 Git 紀錄為準，未 Push。

## 2026-11-13 M2 MinIO 原始文件儲存元件

- 依 [MinIO Python SDK 官方 API](https://github.com/minio/minio-py/blob/master/docs/API.md) 的 `put_object` 介面，新增固定版本 `minio==7.2.20`。`object_storage.store_pdf` 只接受最多 10 MiB、具 `%PDF-` 檔頭的輸入；使用伺服器產生的 UUID 物件鍵，固定 `application/pdf`，回傳 SHA256 與大小，不使用使用者檔名。此檔頭檢查不等同安全掃描或完整 PDF 驗證。
- 在獨立 tmpfs MinIO 容器執行寫入、讀回、格式與大小拒絕、刪除的整合測試，結果 **1 passed**，容器已清理。`pip-audit -r requirements-dev.txt --progress-spinner off` 回報 **No known vulnerabilities found**。目前儲存元件沒有對外 API；私有 Bucket 建立、租戶授權、資料庫交易、上傳失敗補償、惡意檔掃描與解析沙箱仍待後續工作。MinIO 伺服器映像來源的信任評估仍未完成。
- 本輪開始時官方 5 小時與每週額度均剩餘 100%；文件讀取 API 已提交 `d9e51f3`，未 Push。此項提交 SHA 以本輪 Git 紀錄為準。

## 2026-11-13 M2 文件讀取 API

- 起始本機 `main` 乾淨，領先遠端三筆；GitHub `main` 仍為 `66aabc9`，未 Push。官方額度開始時 5 小時與每週視窗均剩餘 100%。
- 新增僅回傳中繼資料的 `GET /api/v1/documents/{document_id}`。JWT 與 `X-Tenant-ID` 必填；`get_tenant_context` 重驗有效成員資格，SQL 再以租戶、文件、目前角色的 ACL 及未刪除狀態篩選。無權限與不存在均回 404，不回傳原始文件或索引內容。
- 更新 API 契約與 OpenAPI 契約測試，新增 PostgreSQL 整合測試。先執行新契約測試，因端點尚未實作而如預期失敗；實作後在新建 tmpfs PostgreSQL 從空白套用 Alembic 至 `0006_documents`，執行文件 API、文件跨租戶約束、身分驗證 PostgreSQL 與 SQLite 測試，結果 **11 passed、8 warnings**。測試容器已清理。
- 文件上傳、版本發布、MinIO 寫入、解析、索引、檢索與問答仍未實作。資料庫目前不能保證已選版本處於 `ready`，也尚未限制 Owner 必須是同租戶成員；對外只開放 ACL 保護的 Metadata 讀取。

## 2026-11-13 M1 驗收決策與 M2 工作清單

- M1 判定：**Accepted with Known Issues（有條件驗收通過）**。GitHub `main` 與本機起始 `HEAD` 同為 `66aabc9488ab8f5fe296c8e20d913f7415ca6180`，工作目錄起始乾淨。[最新 M1 CI](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43320328553)五項 Job 與[最新 Gitleaks](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43320328556)成功。本機最後一次新隔離環境 E2E 為 4 passed；新增再次登出測試的 SQLite 案例為 7 passed。沒有目前可重現的 M1 Blocker；歷史登出 500 根因未確認，見[待追蹤紀錄](issues/LOGOUT-500.md)。新增的 PostgreSQL 斷言待下次 CI 驗證。本輪未執行 Push。
- M2 工作清單（依相依順序拆為可驗收小項）：
  1. 文件上傳與版本管理：Metadata、ACL、版本 Schema 與交易不變條件；再實作 API 與 Contract Test。
  2. MinIO 原始文件儲存：受控物件鍵、檔案大小／類型限制、清理與失敗補償。
  3. 文件解析與 Chunking（區塊切分）：不可信文件隔離解析、頁碼及可追溯區塊。
  4. Embedding（向量嵌入）：模型與版本紀錄、批次處理、失敗重試界線。
  5. Qdrant 索引：帶租戶與 ACL 資訊的可重建索引、Ready 後發布版本。
  6. Tenant／ACL 權限篩選：檢索前篩選與回應前 PostgreSQL 重驗。
  7. Hybrid Retrieval（混合檢索）：Dense／Sparse 融合與排序測試。
  8. Citation（來源引用）：文件版本、區塊、頁碼與原文驗證。
  9. RAG Evaluation（檢索評估）：固定合成／公開資料集、Recall@5、引用正確率及拒答率。
- M2 首項實作：`apps/api/migrations/versions/0006_documents.py` 建立文件、版本、ACL 與同租戶複合外鍵；`apps/api/tests/test_documents_postgres.py` 驗證跨租戶版本／ACL 拒絕及 `current_version` 必須指向現有版本。隔離 tmpfs PostgreSQL 從空白套用 Alembic 至 head，並執行文件及登出整合測試共 **3 passed、1 warning**；容器已清理。`ready` 後發布、Owner 同租戶成員資格、SHA256 去重、上傳、MinIO、解析、索引及問答仍為規劃中，禁止提前開放對外 API。此項提交 SHA 以本輪 Git 紀錄為準。
- 本輪結束時官方額度工具回報 5 小時視窗已用 85%（剩餘 **15%**）、每週已用 43%（剩餘 57%）。已達 ≤15% 停止門檻，不再啟動新工作；待額度恢復後再繼續 M2。未使用額度重設點數。

## 2026-11-13 自動續作

- M1-05 第六項：新增獨立 tmpfs PostgreSQL／Redis 的 `docker-compose.e2e.yml`、執行時產生合成帳密的跨平台執行器、Playwright Test 四項案例與 GitHub Actions `e2e` Job。驗證未登入、錯誤密碼、登入後租戶切換與登出、跨租戶 404 及撤銷 Session 後 401。功能提交 `83f57a1`（`test: 加入隔離的 Playwright 登入與租戶驗收`）；詳細流程見 [E2E 驗收紀錄](M1-E2E-VERIFICATION.md)。
- 本機驗證：Headless Chromium 完整測試最後兩次均為 4 passed；`npm run build --prefix apps/web`、提交前安全測試 6 passed、`npm audit --prefix apps/web --audit-level=high` 0 個已知漏洞；E2E 測試容器已清理。首次 seed 因模組路徑缺失失敗，補上隔離容器 `PYTHONPATH` 後解決。另一次 E2E 的跨租戶案例登出請求回 500，後續未重現；保留為未解風險，失敗時執行器僅回報 API 例外類型，不輸出憑證。`git diff --cached --check` 與 Gitleaks 9 個檔案暫存掃描、Hook 再掃描均通過。
- 待推送範圍：檢查時本機 `main` 相對 `origin/main` 超前 1 筆，即 `83f57a1`，Staged Diff 為空。Gitleaks 對 `origin/main..HEAD` 掃描 1 筆 Commit、約 15.76 KB，未發現機密。遠端追蹤分支已在本輪期間更新，推送前須再核對；未執行 Push。官方額度：此項提交後 5 小時剩餘 58%、每週剩餘 64%。
- M1 驗收尚未完成：遠端 Python、C#、React、Compose、Secret Scan、Playwright Job 未就本次 E2E Commit 取得結果；乾淨資料庫初始化案例在既有資料庫跳過，隔離 E2E 已驗證 Alembic 建立新資料庫。間歇性登出 500 須持續追查，不得視為已修復。
- 遠端唯讀核對：`origin/main` 的 `58213d1` 已有 [M1 建置工作](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43316334610)與[機密掃描工作](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43316334596)成功結果；前者的 Python、dotnet、frontend、compose 四個 Job 均成功，後者的 Gitleaks Job 成功。這些結果不包含本輪新增的 E2E Job 與本機待推送 Commit。
- 間歇性登出 500 追查：執行器新增可轉交 Playwright 參數，提交 `79799b7`（`test: 支援隔離環境重複執行 Playwright 案例`）；以 `--grep=API --repeat-each=4` 在隔離資料庫重跑跨租戶與登出案例，4 passed，未再出現 500。`git diff --cached --check` 與 Gitleaks 暫存區 2 個檔案掃描、Hook 再掃描通過。原因尚未確定，不宣稱已修復；提交後官方額度為 5 小時剩餘 45%、每週剩餘 62%。
- 追加追查：在六個新建的隔離環境重跑完整 Playwright E2E，各為 4 passed；測試容器均已清理。檢視 Session CHECK、JWT 驗證、登出更新與 Tenant Context，未找到可確認的一次性 500 根因；原失敗容器已清理，沒有該次 API Traceback 可供還原。未以重試或放寬驗證掩蓋問題。官方額度檢查為 5 小時剩餘 38%、每週剩餘 61%。
- 遠端追蹤分支在本輪期間由外部更新至 `6af29ac`，本代理未執行 Push。[M1 CI](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43319565777)的 Python、dotnet、frontend、compose、e2e 均成功，E2E Log 為 4 passed；[Gitleaks](https://github.com/kuangltw/enterprise-ai-operations-agent/actions/runs/43319565690)成功。遠端亦未重現 500，但不能據此宣稱缺陷已修復。

- 本輪重新查詢官方額度：開始時 5 小時剩餘 98%、每週剩餘 70%；Git 工作區乾淨。瀏覽器控制工具僅回報空的 MCP Apps 分頁及原生 app-server 啟動失敗，Chrome DevTools 也找不到瀏覽器，因此 M1-04 互動驗收尚未執行。
- M1-05 第三項：受保護 API 於 OpenAPI 宣告 HTTP Bearer Security Scheme，並以 Contract Test 檢查登入端點公開、受保護端點需 Bearer；另驗證錯誤格式的憑證仍回 401。同步 API 契約文件。提交 `46a62bd`（`test: 補齊 Bearer 驗證的 OpenAPI 契約`）。
- 驗證：重建 API 映像，使用 Compose PostgreSQL／Redis 與兩種整合測試旗標執行 `python -m pytest -p no:cacheprovider -q`，39 passed、1 skipped（既有資料庫不適用空白初始化案例）、6 個既有棄用警告。`git diff --cached --check` 通過；Gitleaks 掃描 3 個暫存檔未發現機密，Hook 提交前再掃描通過。未新增依賴。提交後官方額度為 5 小時剩餘 90%、每週剩餘 69%。
- 下一項：M1-05 依賴安全稽核與本機 Compose 完整驗收；遠端 CI 須 Push 後才能執行，但本循環禁止自動 Push。
- M1-05 第四項：新增 `apps/web/package-lock.json`，Docker 與 GitHub Actions 前端建置改用 `npm ci`；CI 加入 `npm audit --audit-level=high`。提交 `0fce7fd`（`ci: 鎖定前端相依版本並執行漏洞稽核`）。
- 驗證：本機 `npm audit --prefix apps/web --audit-level=high` 回報 0 個漏洞；`docker compose build web` 中 `npm ci`、TypeScript、Vite 均成功；`docker compose config --quiet` 通過。`git diff --cached --check` 與 Gitleaks 暫存區 3 個檔案掃描均通過，提交 Hook 再掃描通過。嘗試 Python `pip_audit` 時本機尚未安裝該工具，待下項補做；新增的前端間接依賴已納入 npm audit。提交後官方額度為 5 小時剩餘 85%、每週剩餘 68%。
- 下一項：執行 Python 依賴稽核、Compose Migration 與完整回歸；M1-04 瀏覽器互動及遠端 GitHub Actions 仍待可用工具或人工 Push。
- M1-05 第五項：在暫時性 API 容器安裝 `pip-audit` 並解析 `requirements-dev.txt`，結果 `No known vulnerabilities found`。重跑本機 Alembic Migration 成功；`docker compose build demo-erp` 成功，`docker compose up -d` 啟動完整服務且 API、Demo ERP、資料庫與 Redis 健康。本機 Web 首頁 200、經 Web 代理的未登入 `/api/v1/auth/me` 401、API `/health/ready` 200。
- 安全回歸：第一次執行提交前安全測試因目前終端 PATH 缺少 Gitleaks 而失敗；以已安裝的 Gitleaks 路徑重新執行 `python -m unittest discover -s tests/security -p test_*.py -v`，6 項通過。此為環境設定問題，未修改或放寬測試。API 全套 PostgreSQL／Redis 回歸在第三項工作已執行，39 passed、1 skipped；遠端 GitHub Actions 仍未執行。此次僅更新驗收紀錄，未改動依賴或業務程式。
- 剩餘：M1-04 實際瀏覽器登入／租戶選擇互動，乾淨資料庫首次初始化、遠端 CI。不得為驗證乾淨資料庫刪除現有 Docker Volume；本機現有資料庫的空白初始化案例維持跳過。
- **本輪停止條件：**官方額度為 5 小時剩餘 76%、每週剩餘 66%，未達 15% 門檻；但 M1-05 遠端 GitHub Actions 驗收需要外部 Push，屬自主循環禁止操作。瀏覽器控制目前無可用分頁，M1-04 成功登入與租戶切換尚未通過視覺互動驗收。停止建立新任務，M1 不標示完成，也不進入 M2。下一輪在使用者自行 Push 並提供 CI 結果、且瀏覽器工具可用後，先完成這兩項驗收；再核對 M1 完成條件。

- 官方 Codex 額度恢復後續作：開始時 5 小時剩餘 100%、每週剩餘 84%；工作區 Git 狀態乾淨。一次性 Thread Automation `m1` 已在喚醒後刪除，避免重複執行。
- 第十二項工作：新增 `apps/api/src/create_tenant.py` 及 PostgreSQL 整合測試；資料庫操作員可指定既有啟用 User 作為新租戶首位 admin，租戶與 Membership 在同筆交易寫入。同步 API 契約及啟動文件。未提供租戶 admin 可呼叫的全域建立租戶 API，避免任意擴張租戶。
- 測試：Docker API 映像建置成功；在既有 PostgreSQL、Redis Compose 服務以合成資料執行 `python -m pytest -p no:cacheprovider -q`，結果 28 passed、1 skipped（空白資料庫初始化案例，因現有資料庫已初始化）、6 個既有棄用警告。新租戶案例以外層交易回滾，未建立真實租戶。
- Code Review 與安全：檢查啟用 User 狀態、交易原子性、明確操作員確認及停權帳號拒絕；`.gitignore` 與本機 Hook 已核對。`git diff --cached --check` 通過，Gitleaks 8.30.1 掃描 4 個暫存檔未發現機密；未新增依賴。測試容器第一次未安裝 pytest、第二次因 Windows Shell 引號錯誤未執行，改用互動式容器安裝開發依賴後完成測試。
- 功能提交：`1ccbce5`（`feat: 新增受控租戶建立指令`）。提交後官方額度為 5 小時剩餘 93%、每週剩餘 83%，未觸發停止條件。
- 尚未完成：M1-02 完整驗收、M1-03 授權與隔離、M1-04 前端、M1-05 整合驗收。下一項先驗證新租戶建立後的可見性與跨租戶拒絕。
- 第十三項工作：新增新租戶建立後的 API 整合案例。首位 admin 可登入並查詢新租戶；無成員資格的另一位 User 查詢該租戶回 404，租戶列表為空。合成資料由外層交易回滾。提交 `1a24907`（`test: 驗證新租戶只對管理員可見`）。
- 回歸測試：重建 API 映像後在 Compose PostgreSQL、Redis 上執行完整 API 測試，29 passed、1 skipped、6 個既有棄用警告。`git diff --cached --check` 與 Gitleaks 掃描 1 個暫存檔均通過；未新增依賴。提交後官方額度為 5 小時剩餘 89%、每週剩餘 83%，可繼續 M1-02 完整驗收。
- M1-02 本機功能審查：JWT 宣告不含可自行宣稱的 Role／Tenant，受保護端點重新查詢 User、Session 與 Membership；停權及成員撤銷均已測試。新租戶建立僅限資料庫操作員的受控指令。完整 M1 Contract／CI／乾淨資料庫驗收仍列於 M1-05，不宣稱已完成。
- M1-03 首項：新增 `TenantContext` 相依性與 `GET /api/v1/tenants/current`，每次依 JWT 身分及 `X-Tenant-ID` 查詢啟用租戶的 Membership；跨租戶及停用租戶均回 404。同步 OpenAPI 路徑測試及 API 契約。提交 `7fe6f80`（`feat: 建立可信租戶上下文查詢`）。
- 測試與安全：Docker API 映像重建、Compose PostgreSQL／Redis 完整 API 測試 29 passed、1 skipped、6 個既有棄用警告；`git diff --cached --check` 通過，Gitleaks 掃描 5 個暫存檔未發現機密；未新增依賴。提交後官方額度為 5 小時剩餘 85%、每週剩餘 82%，可繼續 Role Policy。
- M1-03 第二項：建立 `Role Policy` 與可重用的 `require_permission` 相依性，會員管理端點也改採同一政策。角色矩陣依安全規格實作，未知角色及未知權限一律拒絕。ACL、倉庫範圍與職責分離尚須另行檢查。提交 `c7b8a86`（`feat: 新增可重用角色授權政策`）。
- 驗證：API 映像重建與 Compose PostgreSQL／Redis 完整測試 35 passed、1 skipped、6 個既有棄用警告；暫存差異檢查通過，Gitleaks 掃描 4 個檔案未發現機密。無新增依賴。提交後官方額度為 5 小時剩餘 80%、每週剩餘 81%；下一項為倉庫資料範圍的 Schema 與授權檢查。
- M1-03 第三項：Alembic `0004_warehouse_scopes` 建立以複合外鍵綁定 Membership 的倉庫範圍表；無明確資料列即無倉庫權限，撤銷 Membership 時連動刪除。同步 Schema 文件及 PostgreSQL 跨租戶外鍵測試。提交 `4a7cddc`（`feat: 建立成員倉庫授權範圍結構`）。
- 資料庫驗證：`docker compose build agent-migrate`、`docker compose run --rm agent-migrate` 首次及重跑均成功；API 映像重建後完整測試 36 passed、1 skipped、6 個既有棄用警告，合成資料回滾。`git diff --cached --check` 通過，Gitleaks 掃描 3 個檔案未發現機密；未新增依賴。未執行 downgrade 以免破壞現有開發資料庫。
- 風險與下一項：ERP 位於獨立資料庫，無法對倉庫代碼做跨資料庫外鍵；授權寫入與 ERP 讀取前仍須檢查倉庫存在及租戶歸屬。提交後官方額度為 5 小時剩餘 74%、每週剩餘 80%。下一項為 Warehouse Scope 查詢與授權相依性。
- M1-03 第四項：新增 `/tenants/current/warehouse-scopes` 分頁列表與單筆代碼檢查，先經 Tenant Context 與 `inventory.read` 角色政策，再以 `(tenant_id,user_id,warehouse_code)` 查詢明確授權；跨租戶及未授權代碼回 404。提交 `45cfccc`（`feat: 新增租戶倉庫範圍查詢與檢查`）。
- 測試：首次完整 API 測試發現 PostgreSQL 無法推斷空 `cursor` 參數型別；改由程式在提供 cursor 時才加入參數化條件後，重建映像與重跑完整測試為 37 passed、1 skipped、6 個既有棄用警告。`git diff --cached --check` 通過，Gitleaks 掃描 5 個檔案未發現機密；未新增依賴。
- 目前限制：倉庫授權寫入尚未提供受控操作，ERP 倉庫存在與租戶歸屬尚未驗證，現階段僅可查詢已記錄的代碼；不得視為 ERP Read API 的完整授權。提交後官方額度為 5 小時剩餘 66%、每週剩餘 79%。
- M1-03 第五項：新增 `0005_tenant_warehouses` Migration，以全域唯一倉庫代碼登錄租戶，並以複合外鍵限制 Membership 倉庫 Scope 只能指向同租戶倉庫。PostgreSQL 測試涵蓋無 Membership 與錯租戶代碼拒絕。提交 `a075fc9`（`feat: 約束倉庫代碼的租戶歸屬`）。
- 驗證：Migration 套用與重跑成功；API 映像重建後完整測試 37 passed、1 skipped、6 個既有棄用警告；`git diff --cached --check` 通過，Gitleaks 掃描 3 個暫存檔未發現機密。未新增依賴，未執行破壞性 downgrade。
- 風險與下一項：若既有環境已有未登錄的 Scope 資料列，此 Migration 會安全失敗，須由操作員先核實歸屬；目前本機套用成功。仍需受控登錄倉庫與分配 Scope 的流程，且 ERP 實際倉庫歸屬需在後續整合驗證。提交後官方額度為 5 小時剩餘 60%、每週剩餘 78%。
- M1-03 第六項：新增資料庫操作員互動式倉庫登錄指令，要求先在 ERP 核實代碼與租戶歸屬，再明確確認。停用租戶、無效代碼及跨租戶重複代碼均拒絕；沒有讓一般租戶 admin 自行認領任意倉庫。提交 `f8da34c`（`feat: 新增受控倉庫代碼登錄指令`）。
- 測試：Docker API 映像重建後完整測試 38 passed、1 skipped、6 個既有棄用警告；合成登錄資料回滾。`git diff --cached --check` 通過，Gitleaks 掃描 3 個檔案未發現機密，無新增依賴。未對真實 ERP 倉庫執行登錄。提交後官方額度為 5 小時剩餘 55%、每週剩餘 77%。下一項為 admin 分配成員倉庫 Scope 的 API。
- M1-03 第七項：租戶 admin 可對本租戶現有成員 `PUT`／`DELETE` 已登錄的倉庫 Scope；不接受未登錄代碼、其他租戶或非 admin，重複授予安全，撤銷 Membership 時 Scope 連動清除。同步 API 契約與 OpenAPI 路徑測試。提交 `b945c0c`（`feat: 允許管理員分配已登錄倉庫範圍`）。
- 驗證：Docker API 映像重建後完整測試 38 passed、1 skipped、6 個既有棄用警告；`git diff --cached --check` 通過，Gitleaks 掃描 4 個暫存檔未發現機密，無新增依賴。提交後官方額度為 5 小時剩餘 48%、每週剩餘 76%。M1-03 的本機身分、角色、租戶與倉庫 Scope 基礎已實作；ERP 實際存取點複驗須於 M3 完成。
- M1-04 首項：React 提供登入、登出、租戶選擇、受保護功能概覽與 API 錯誤處理；JWT 僅存記憶體，不寫入 Local Storage。租戶列表依 Cursor 取完所有頁，選擇租戶時再次呼叫受保護的 `/tenants/current`。Nginx 對 `/api/` 使用同源固定代理。提交 `70050e6`（`feat: 建立登入與租戶選擇前端`）。
- 驗證：`docker compose build web` 的 TypeScript 與 Vite 建置通過；`docker compose config --quiet` 通過；`docker compose up -d web` 啟動成功，本機 HTTP 首頁回 200。前端代理 `/api/v1/auth/me` 回 503，原因是本機 Compose JWT 金鑰尚未設定為有效值，符合後端安全預期，未用真實憑證測試。瀏覽器工具找不到設定的 Chrome 可執行檔，UI 互動與視覺驗收未執行。`git diff --cached --check` 通過，Gitleaks 掃描 7 個檔案未發現機密；未新增依賴。
- 官方額度：提交後 5 小時剩餘 38%、每週剩餘 75%。下一項為 M1-05 Contract／安全／CI 整合驗收；前端登入成功路徑尚需瀏覽器驗證。
- M1-05 首項：統一 FastAPI 請求驗證錯誤為既定 `error` 格式，422 回 `VALIDATION_ERROR` 且不回傳輸入原文，並更新 API 契約與測試。提交 `9a3790f`（`feat: 統一請求驗證錯誤格式`）。
- 驗證：Docker API 映像重建後完整 PostgreSQL 測試 39 passed、1 skipped（Redis 整合案例尚未啟用）、6 個既有棄用警告；暫存差異與 Gitleaks 3 個檔案掃描通過，無新增依賴。提交後官方額度為 5 小時剩餘 30%、每週剩餘 74%。下一項為 CI 整合測試工作。
- M1-05 第二項：GitHub Actions 的 Python 工作新增 PostgreSQL、Redis 服務與 Alembic Migration，啟用兩種整合測試。提交 `4f03783`（`ci: 執行資料庫與 Redis 整合測試`）。本機以兩種整合旗標實際執行 40 passed、6 個既有棄用警告；暫存差異檢查與 Gitleaks 掃描 1 個檔案通過。遠端 GitHub Actions 尚未執行，不宣稱遠端 CI 通過。提交後官方額度為 5 小時剩餘 23%、每週剩餘 72%。
- **掃描判定修正：**全工作目錄 Gitleaks 曾在本機 `.env` 回報 2 筆 `generic-api-key` 特徵，在 `tests/security/__pycache__/test_pre_commit.cpython-312.pyc` 回報 1 筆 `aws-access-token` 特徵，因而暫停。重新核對後，兩檔均未被 Git 追蹤，暫存區為空，Git 歷史 126 筆 Commit 掃描未發現機密；目前沒有提交或外洩證據。這次將「被忽略的本機檔案命中」誤判為外洩停止條件，已更正。未讀取或記錄機密值；本機 `.env` 仍須維持忽略，不應提交。
- 額度與後續：重新查詢官方 Codex 額度先為 5 小時剩餘 16%、每週剩餘 71%；完成本次安全判定修正提交 `455264d` 後，5 小時剩餘 13%、每週剩餘 71%，已觸發 ≤15% 停止條件，不再啟動新任務。下一輪先查額度與 Git 狀態，再完成 M1-05 遠端 CI、瀏覽器互動驗收、依賴漏洞檢查及完整回歸。M1-04 的瀏覽器成功登入路徑仍未驗證；M1-05 未完成，不進入 M2。

## 2026-11-12 M1-02 自主開發循環

- 啟動核對：M1-01 的四筆提交依序為 `736e665`、`30d079b`、`e01f8a8`、`308b81a`，與本機驗證紀錄一致；既有進度檔已存在，本輪更新其交接狀態。
- 首項工作：新增 `apps/api/src/passwords.py` 與 `apps/api/tests/test_passwords.py`。使用 scrypt、每筆隨機鹽值、定長參數與常數時間比較；不接受異常雜湊參數。
- 測試：WSL `python3 -m pytest -p no:cacheprovider -q tests/test_passwords.py` 為 3 passed；Docker API 映像以合成資料庫連線設定執行全部 API 測試為 6 passed、1 個既有棄用警告。第一次 WSL 全套測試因環境未安裝 FastAPI 無法收集，已改於 Docker 完成回歸測試。
- 審查與機密掃描：暫存區僅含上述兩個新檔；`git diff --cached --check` 通過，Gitleaks 8.30.1 掃描 2 個暫存檔未發現機密；未新增依賴套件。
- 功能提交：`d0d8a910ffcc7482c1953778ae26abca2fd42ba1`。尚無登入、JWT 或 Session API，M1-02 未完成。
- Git 注意事項：啟動時 51 個既有追蹤檔呈現 CRLF 換行差異；`git diff --ignore-space-at-eol` 無內容差異。本輪僅暫存明確的新檔，不納入其餘換行差異。
- 額度：官方 Codex 使用量工具回報本輪首項完成後 5 小時剩餘 67%、每週剩餘 94%，尚未觸發 15% 停止門檻。
- 第二項工作：新增 `0002_sessions` Alembic Migration 並同步 Schema 文件，支援工作階段到期及撤銷時間欄位。提交 `744d4c5c875fe9777194f4408ef5b5b2ba8f795e`。
- 資料庫驗證：`docker compose build agent-migrate` 與 `docker compose run --rm agent-migrate` 成功；版本為 `0002_sessions`，重跑 Migration 成功。PostgreSQL 交易以合成使用者驗證有效 Session 可寫入、錯誤到期時間及錯誤撤銷時間被 CHECK 拒絕；交易均已回滾。
- 回歸與安全：Docker API 測試 6 passed、1 個既有棄用警告；`git diff --cached --check` 通過，Gitleaks 掃描 2 個暫存檔未發現機密；未新增依賴套件。Migration 未測試 downgrade，避免破壞現有開發資料庫。
- 官方額度：第二項完成後 5 小時剩餘 64%、每週剩餘 94%，未觸發停止條件。下一項為 JWT 驗證及登入流程。
- 第三項工作：新增固定 HS256 的短效 JWT 簽發及驗證元件；必要宣告包含 `sub`、`jti`、`iss`、`aud`、`iat`、`exp`，不信任 Token 自述的 Tenant 或 Role。提交 `6767d0a3fbd72d12d41360683cee71ef428e872c`。
- 測試與稽核：Docker API 測試 10 passed、1 個既有棄用警告；`pip-audit -r requirements-dev.txt` 未發現已知漏洞；`git diff --cached --check` 通過，Gitleaks 掃描 4 個暫存檔未發現機密。PyJWT 固定為 2.15.1。
- 官方額度：第三項完成後 5 小時剩餘 60%、每週剩餘 93%。下一項為將 JWT、Session 與使用者狀態接入登入 API。
- 第四項工作：新增 `/api/v1/auth/login`、`/me`、`/logout`，每次受保護請求查詢 User 與 Session 狀態，登出寫入撤銷時間；未設有效 JWT 金鑰時登入拒絕服務。同步 Compose、`.env.example`、API 契約及開發文件。提交 `7c85cfa2bcf8f06db37fe286b4f240c6c9cec8fe`。
- 測試：`docker compose config --quiet` 與 `docker compose build api` 成功；Docker Compose 連接實際 PostgreSQL 的完整 API 測試為 16 passed、6 個棄用警告。PostgreSQL 整合測試以外層交易回滾合成資料；OpenAPI 路徑契約測試通過。
- 安全審查：`git diff --cached --check` 通過，Gitleaks 掃描 10 個暫存檔未發現機密。登入尚無 Rate Limit（速率限制），目前 Compose API 僅綁本機 `127.0.0.1`；後續須在擴大暴露前補上限制。尚無受控建帳與租戶 API，M1-02 未完成。
- 官方額度：第四項完成後 5 小時剩餘 54%、每週剩餘 92%。下一項先補登入速率限制。
- 第五項工作：登入前以 Redis Lua Script 原子計數，限制來源 IP 每 60 秒 10 次、帳號每 300 秒 5 次；帳號以 HMAC 鍵識別，不儲存 Email 原文。Redis 失效時登入回 503。提交 `14616966181080857b265353a0cfa7f3cd9057bc`。
- 測試與安全：Compose API 與實際 PostgreSQL、Redis 的完整測試 21 passed、6 個棄用警告；Redis 整合案例驗證第 6 次遭拒及兩類 Key 的 TTL。`docker compose config --quiet` 通過；`pip-audit -r requirements-dev.txt` 未發現已知漏洞；`git diff --cached --check` 通過，Gitleaks 掃描 11 個暫存檔未發現機密。
- 官方額度：第五項完成後 5 小時剩餘 47%、每週剩餘 91%。下一項為受控建立使用者與租戶。
- 第六項工作：新增只限空白資料庫的互動式首次建帳指令，在單筆交易建立 User、Tenant 與 admin Membership；密碼由隱藏輸入讀取，已有資料時拒絕重做。提交 `9a730b56ea8e19cf042193bf005fb8e93eff97fb`。
- 測試與安全：實際 PostgreSQL 首次建帳、防重複及交易回滾案例在完整 API 測試中通過，總計 25 passed、6 個既有棄用警告；`git diff --cached --check` 通過，Gitleaks 掃描 5 個暫存檔未發現機密。未執行真實管理員建帳，避免佔用或污染本機開發資料庫。
- 官方額度：第六項完成後 5 小時剩餘 43%、每週剩餘 91%。下一項為租戶列表與成員資格查詢 API。
- 第七項工作：新增只列出目前使用者所屬啟用租戶的列表與單筆查詢 API，列表以 UUID Cursor 分頁；其他使用者的租戶與不存在租戶均回 404。提交 `8072e223739913e95b216386c5ac23146ccae8ef`。
- 測試與安全：實際 PostgreSQL 驗證跨租戶查詢、停用租戶隱藏與 Cursor；完整 API 測試 25 passed、6 個既有棄用警告。`git diff --cached --check` 通過，Gitleaks 掃描 6 個暫存檔未發現機密；未新增依賴。
- 官方額度：第七項完成後 5 小時剩餘 36%、每週剩餘 90%。下一項先補 Email 大小寫唯一約束，再建立受控使用者與 Membership 寫入。
- 第八項工作：新增 `0003_email_case_unique` Migration，以 PostgreSQL 唯一索引阻止 Email 大小寫變體重複，並同步 Schema。提交 `ac293487ec29e92684f9539391032b47703e5a35`。
- 驗證：套用前只讀檢查為 0 組大小寫重複；Migration 套用至 `0003_email_case_unique` 並成功重跑。PostgreSQL 整合測試確認重複 Email 被拒絕且合成資料回滾；完整 API 測試 26 passed、6 個既有棄用警告。`git diff --cached --check` 通過，Gitleaks 掃描 3 個暫存檔未發現機密。
- 官方額度：第八項完成後 5 小時剩餘 31%、每週剩餘 89%。下一項為受控 User 與 Membership 寫入 API。
- 第九項工作：新增租戶 admin 專用的成員建立 API，鎖定呼叫者 Membership，交易內建立新 User 與 manager／staff／viewer Membership；非 admin 回 403、跨租戶回 404、重複 Email 回 409，禁止建立新的 admin。提交 `9fe54638e36d382b857ea420983930094e8e9f71`。
- 測試與安全：實際 PostgreSQL 的 admin 建帳、角色限制、跨租戶與重複帳號案例通過；完整 API 測試 27 passed、6 個既有棄用警告。`git diff --cached --check` 通過，Gitleaks 掃描 7 個暫存檔未發現機密；未新增依賴。
- 官方額度：第九項完成後 5 小時剩餘 24%、每週剩餘 88%。M1-02 仍需成員角色與停權管理，尚未進入 M1-03。
- 第十項工作：租戶 admin 可變更 manager／staff／viewer 角色及撤銷這些成員的指定租戶 Membership；其他租戶回 404、非 admin 回 403，admin Membership 不可變更。提交 `8a3a75ac362b1d1125745e29287ed8111a75129b`。
- 測試與安全：實際 PostgreSQL 驗證角色變更、跨租戶拒絕、admin 保護及撤銷後租戶列表立即更新；完整 API 測試 27 passed、6 個既有棄用警告。`git diff --cached --check` 通過，Gitleaks 掃描 5 個暫存檔未發現機密；未新增套件或 Schema。
- 官方額度：第十項完成後 5 小時剩餘 19%、每週剩餘 87%。下一項為受控全域 User 停權與 Session 撤銷；完成後重新查詢額度。
- 第十一項工作：新增資料庫操作員的互動式全域 User 停權指令，在單筆交易停權 User 並撤銷其所有 Session；租戶 admin API 不具此權限。提交 `65fb1d3a0d252e2ced5008acf0d366157a0394cb`。
- 測試與安全：實際 PostgreSQL 驗證停權後既有 JWT 與新登入均回 401、重複停權可安全執行、所有 Session 已撤銷；合成資料已回滾。完整 API 測試 28 passed、6 個既有棄用警告。`git diff --cached --check` 通過，Gitleaks 掃描 4 個暫存檔未發現機密；未對真實帳號執行停權。
- **停止條件：**官方 Codex 額度工具在第十一項完成後回報 5 小時剩餘 12%、每週剩餘 86%；5 小時額度已低於 15%，本輪停止啟動新任務，未進入 M1-03、M1-04 或 M1-05。
- 下一輪：先重查官方適用額度與 Git 狀態，確認可繼續後從 M1-02 的新租戶建立權限設計與 API／受控操作流程開始；再完成 M1-02 完整驗收，依序進入 M1-03、M1-04、M1-05。GitHub Actions 遠端執行、完整 Contract Test、前端及端對端驗收仍未完成。

## 2026-11-12 本機 Git 機密防護驗證

- Gitleaks 8.30.1 透過 Winget `Gitleaks.Gitleaks` 使用者層級安裝；Winget 從 [官方 Release](https://github.com/gitleaks/gitleaks/releases/tag/v8.30.1) 下載並驗證安裝檔雜湊。使用者 PATH 已更新；安裝前啟動的終端機需重新載入 PATH。
- 目前 Repository 的 Local Git Configuration 已設定 `core.hooksPath=.githooks`。Git for Windows 使用可執行的 `python` 入口；Hook 的 Gitleaks `dir --no-banner --redact --exit-code 1` 參數與已安裝版本相容。
- `python -m unittest discover -s tests/security -p 'test_*.py' -v`：6 項通過，包含正常提交、`.env` 拒絕、官方合成密鑰拒絕、缺少 Gitleaks 時拒絕、只掃 Git Index，以及輸出不洩漏檔名或密鑰。測試以隔離 Git Repository 的 `git commit` 實際觸發 Hook。
- Secret Scan Workflow 的 YAML 與最小 `contents: read` 權限已在本機解析檢查；修正 Go module 安裝路徑，並在官方 Go 1.24 容器實際安裝 Gitleaks v8.28.0。工作目錄與 Git 歷程掃描指令已檢查；遠端 GitHub Actions 執行仍待驗證。
- `gitleaks git --log-opts=--all`、暫存區掃描均通過；已追蹤檔案沒有高風險機密檔名。Compose 服務僅將 Web、API、Demo ERP 綁定 `127.0.0.1`；`docker compose config --quiet` 與四個映像建置通過。
- `pip-audit` 對 Python 開發相依套件解析 27 個套件、`npm audit` 對前端臨時解析 70 個套件、.NET SDK 容器對直接與轉接套件稽核，均未回報已知漏洞。Python 與 Node 版本範圍沒有鎖定檔，後續安裝結果仍可能不同。
- 安全修正 Commit：`141ffae9f35f91ecde0e16060ac10d9447d186f0`。未執行 Git Push。

## 尚待確認事項

- GitHub Actions 遠端 CI 實際結果。
- MinIO 第三方 ECR 映像來源信任與長期供應。
- Python 測試現有的棄用警告。
- 本機 Hook 已在目前 Repository 啟用；其他電腦或重新 Clone 後仍須個別啟用。

## 2026-11-13 前端瀏覽器自動化環境

- 工作項目：安裝並驗證 Playwright MCP，修復 Vite 開發服務的本機 `/api` 代理，執行官方頁面與專案登入錯誤流程的瀏覽器互動測試。
- 修改檔案：`.gitignore`、`apps/web/package.json`、`apps/web/vite.config.ts`、`scripts/testing/playwright_mcp_probe.py`、`docs/development/PLAYWRIGHT-MCP-VERIFICATION.md` 及本紀錄；另新增使用者層級的 Playwright MCP 設定，未更動原有 MCP 設定。
- 實際測試：`npx -y @playwright/mcp@latest --version` 回報 `0.0.85`；`npm run build` 通過；`python scripts/testing/playwright_mcp_probe.py` 通過官方 TodoMVC 新增／勾選及本機登入 401 互動測試，兩張 Screenshot 保存在忽略追蹤的 `test-results/`。
- 限制：目前對話需重啟 Codex／建立新對話後確認 Playwright 工具載入；未使用有效帳號，登入成功、租戶選擇與登出未測。詳見 [Playwright MCP 驗收紀錄](PLAYWRIGHT-MCP-VERIFICATION.md)。
- 下一項任務：使用獨立合成測試帳號與資料狀態，補齊前端成功登入、租戶選擇及登出的 E2E 測試。

## Codex 每輪紀錄範本

### 日期與任務編號

- 工作項目：
- 修改檔案：
- 實際測試指令與結果：
- Gitleaks 暫存區掃描結果：
- Commit SHA：
- 未提交變更：
- 無法確認的額度狀態：
- 風險與阻礙：
- 下一項任務：

## 2026-11-28 M2-02 驗收現況複核

- 範圍：既有未提交 MinIO 啟動閘門差異及 M2-02 驗收缺口；命中租戶隔離、背景任務並行與復原強制升級條件。正式整合預計影響至少三個模組（+2），故障邊界仍需設計驗證（+2），合計 4 分；未預定修改 Migration；由主代理進行證據核對，並指定 Architect 與 Security Reviewer 獨立檢視。未進行新的高風險實作或提交。
- WSL 隔離環境執行 `python3 -B scripts/testing/run_index_e2e_isolated.py`：8 passed，涵蓋目前工作樹的既有隔離案例；不能證明正式 Worker、Docker 建立請求永久未終結、daemon 失聯及持久監督。
- 安全審查另於 Windows 執行 MinIO child 單元 6 項、Broker 單元 11 項均通過；未證明 Linux 父程序死亡或啟動阻塞。正式 Parser 仍在取得受監督 handle 前呼叫 Docker 並啟動 stdin，獨立 supervisor、持久 intent 與晚到資源對帳尚未接入。`run_job()` 繼續停用，P1 與 M2-02 驗收維持未完成。
- 本輪未更動功能程式、未提交或掃描暫存區；保留原有未提交變更。下一步依 `M2-02-STARTUP-SUPERVISION.md` 完成正式監督與資料閘門的設計及實作，然後整合 Worker、執行原定回歸與完整獨立安全審查。

## 2026-11-28 M2-02 功能整合與成熟監督方案

- 完成 MinIO READY 重驗、一次性交付與 Linux 父程序死亡防護，提交 `0dd4120`；完成隔離 Worker 組態、Broker Session 逾時所有權修復，提交 `6fd7e74`。兩組差異均經 Architect 與 Security Reviewer 獨立審查，暫存區 Gitleaks 通過。正式 `run_job()` 保持停用。
- Linux MinIO 單元 10 項通過；Windows Broker 13 項、Worker 18 項通過；WSL 隔離 E2E 上傳、READY 後撤權及在途回收 3 passed、5 deselected。詳細範圍見 TEST_EVIDENCE.md。
- 原始 ADR 要求硬截止、獨立終止回收及未知結果對帳，但未指定持久 intent 狀態機；新的 SQL 草稿及 timerfd 元件均為未接入候選，不能當成額外驗收條件。systemd 合成程序群實測與 Compose 整合工作見 M2-02-COMPOSE-INTEGRATION.md。
- Parser 正式啟動與獨立硬截止、回收仍未完成；未放行 Worker、發布或 Cleaner DELETE。未推送；現有非本輪未提交交接文件保留。
- 交接停止原因：使用者要求停止並提交推送；停止前官方五小時額度剩餘 17%。未遭平台安全攔截；子代理在受限沙箱無法直接使用 WSL，主代理獲准後已執行隔離測試。Parser 監督及正式 Compose 整合仍未完成，未啟用的計時元件、SQL 草稿及 systemd probe 作為 WIP 保存。

## 2026-12-05 M2-04-B 修正接續（Windows 工作樹，未提交，暫停待放行審查）

- 承接 HEAD `3983717`，保留前輪 WSL AGY 未提交修正（Token Broker UDS、B2/B3/B4 測試）。本輪補：Broker `SO_PEERCRED` 缺失 fail-closed、拒絕 nobody/nogroup、`socket_mode` 不得含 world／執行位元、secret 不入 `repr`、Search 端強制比對 `collection`，並新增 Broker 硬化單元測試。WSL 單元／契約 9 套件 **87 passed、17 subtests passed**（`/tmp/eaia-b-venv`）。
- 內建 AGY `pro` 唯讀審查（規則更新前執行，來源：本對話內建子代理，非 `hc`）：Security Reviewer `ed3cfe6d` CONDITIONAL PASS（P2×3、P3×5）；Architect `23e61d88` CONDITIONAL PASS（P2×1、P3×5）。僅供參考，不可作放行依據。
- **阻礙**：(1) 無可驗證的 `hc` 唯讀高階審查終端（`hc templates` 為空）；(2) 真實 PostgreSQL／Qdrant／BGE-M3 整合未重跑：Docker Desktop 引擎無法啟動（`com.docker.service` 無權限）、`/tmp/eaia-models` 已清空且缺 `seccomp.h`；(3) AGY 額度 429。B2／B3／B4 真實服務證據仍為待驗，未提交。

- **2026-12-05 真實整合實測（Windows Docker 29.9.3，WSL 執行；一次性 `postgres:16-alpine` x2 升至 0023、`qdrant/qdrant:v1.13.6` `JWT_RBAC=true`，容器於結束後移除、無資料卷）**：`tests/test_m2_04_b_postgres_qdrant.py tests/test_m2_04_a_postgres.py` **10 passed、0 skipped**（53.17s），含 B1 真實 BGE-M3、B2（部分寫入／缺 Sparse／缺 Dense／向量錯配／寫入回覆遺失對帳與發布 409）、B3（獨立 UDS Broker 子程序、未發布 v2／舊版／admin-only 文件／偽候選／跨租戶／不取文／撤權回空、唯讀憑證寫刪與跨集合 403）、B4（不可達 PostgreSQL 回 503 且無連線字串洩漏）、舊版 0022→0023 升級與 A 套件。資產為還原的固定 revision 模型與本機編譯之 `libindex_parser_guard.so`（`systemd --user`）。此為開發端實測，待 hc 雙角色（t3f／t3g）審查後方可提交。

## 2026-12-05 M2-04-B 本機 WIP 交接

- AGY 額度用盡，依使用者指示保存本機 WIP。基準為 `3983717`。Architect 與 Security Reviewer 已透過 hc 使用 GPT-6.1-Sol high 唯讀靜態審查，均要求修正。本次僅保存待修差異與證據，M2-04-B 仍未驗收。
- 續作先以 `git show --stat HEAD` 確認 WIP，再讀本節及 M2-04-B-CODEX-REVIEW-HANDOFF.md。三項 P2 待修：先驗證 Broker 組態並防止重疊實例移除其他實例的 socket；Search API 核對可信 Broker 身分及受控 socket 目錄；將預期的 UDS 路徑查核錯誤轉為去識別的 503。以不同服務帳號補主密鑰隔離證據，並分辨同程序對帳與跨程序重啟測試的涵蓋範圍。
- 上一輪的 10 項整合測試證據見上段。修正後重跑受影響的單元、契約與隔離整合測試，交回 Architect 和 Security Reviewer 針對最終差異重驗，再由 Codex 獨立驗收。待驗期間不得推送、合併或部署。

## 2026-12-05 M2-04-B 修正完成與 hc 雙角色複驗

- 狀態：**修正完成、hc 雙角色複驗通過、待 Codex 獨立驗收**。修正尚未提交，工作樹基準 HEAD `5b1c994`，修正基準 `3983717`（中間含 WIP 提交 `6439336`）。M2-04-B 尚未驗收通過，不得寫成已驗收。
- 風險評分：命中強制條件，因此升級（強制條件不受分數影響）。
  - 身分驗證、授權與租戶隔離：Qdrant 主密鑰與 Search 唯讀憑證邊界、Broker 身分核對、ACL 撤權。
  - 並行與復原：Broker 鎖與 socket 生命週期、B2 部分寫入對帳。
  - 加分項：跨 `knowledge_search`／`qdrant_token_broker`／`settings` 與安全文件至少三模組 +2；Migration／約束 0；規格不明或難以重現 0（間歇失敗為測試環境問題，另依 Bug 調查界線處理）；總分 2。已因強制條件升級。
- 角色與模型：
  - 主代理：Claude Code（Opus 5.5）。
  - implementer／tester：Claude 子代理 Sonnet 5.5；docs：Claude 子代理 Haiku 5.5。
  - 高階審查：Codex，以 hc 指派兩個終端。`t43`（m204b-arch，Architect）、`t44`（m204b-sec，Security Reviewer）。啟動參數皆為 `codex -m gpt-6.1-sol -c model_reasoning_effort=high -s read-only -a never`，畫面頁尾皆顯示 `GPT-6.1-Sol high`，主代理以 `hc get` 核對。
  - Security Reviewer 自述為 gpt-6.1-sol／high、read-only。Architect 表示無法從沙箱內獨立核實模型，以主代理的 hc 啟動紀錄為準。
- 審查歷程：
  - 第 1 輪：兩角色皆 REQUEST CHANGES。Security：root API（P2）、隔離證據不足（P2）、鎖檔錯誤型別（P3）。Architect：B2 跨行程（P2）與 3 項 P3。
  - 第 2 輪：Architect CONDITIONAL PASS；Security REQUEST CHANGES，P2 為 API 子行程與主密鑰持有者共用同一 UID。
  - 第 3 輪：**Security PASS**；**Architect CONDITIONAL PASS**（P0–P2 為 0，3 項 P3 為措辭）。主代理已處理 3 項 P3，僅修改註解與文件，未改動行為。此 P3 處理後未見另行複驗紀錄。
  - 兩角色均註明：此結論不代表正式部署驗收；`sudo -n true` 只是單項提權探測；DrvFS 全域可讀屬開發環境限制；維運者持有主密鑰且具需密碼的 sudo，屬可信管理角色。
- 修改檔案（相對 `3983717`，未提交）：
  - 修改：`.env.example`、`apps/api/src/knowledge_search.py`、`apps/api/src/qdrant_token_broker.py`、`apps/api/src/settings.py`、`apps/api/tests/test_m2_04_b_postgres_qdrant.py`、`apps/api/tests/test_m2_04_b_unit_and_search.py`、`docs/api/CONTRACT.md`、`docs/security/SECURITY.md`。
  - 新增：`apps/api/tests/test_m2_04_b_broker_lifecycle.py`、`apps/api/tests/m2_04_b_subprocess_helpers.py`。
  - 本輪文件：`docs/development/PROGRESS.md`、`docs/development/TEST_EVIDENCE.md`、`docs/development/CURRENT_STATE.md`、`docs/development/M2-04-B-CODEX-REVIEW-HANDOFF.md`、`docs/development/issues/M2-04-WSL2-CLOCK-REGRESSION.md`。
- 修正摘要：
  - P2-2：`settings.py` 新增 `qdrant_token_broker_uid`。`knowledge_search._fetch_readonly_qdrant_token` 改呼叫 `validate_trusted_broker_endpoint`。UID 未設定、≤0、與 API 相同或為 nobody 時回 503。審查後追加：拒絕 API euid 0。
  - P2-3：`QdrantBrokerConfigurationError` 與 `OSError` 統一轉為去識別 503，並以 `from None` 切斷例外鏈。`_acquire_instance_lock` 的 `os.open` OSError（含 symlink ELOOP）轉為 `QdrantBrokerConfigurationError`。503 測試改為真正 HTTP（TestClient）斷言。
  - P2-1：Broker 鎖與 socket 生命週期新增 `test_m2_04_b_broker_lifecycle.py`。
  - B2：原 restart 測試更名為 `..._same_process_reconcile_after_simulated_crash`（崩潰以 BaseException 模擬）。新增 `test_b2_new_python_process_reconciles_partial_write_from_persisted_state_only`，由新 Python 子行程僅依持久資料對帳，lease 識別值由主行程傳入。
  - B3：新增 `test_b3_separate_api_process_without_master_secret_searches_and_cannot_write_qdrant` 與 helper `apps/api/tests/m2_04_b_subprocess_helpers.py`。支援雙帳號與單一帳號回歸模式；單一帳號模式不證明帳號分離。
  - `_find_broker_child` 修正：sudo 1.9 的 use_pty 會產生 root monitor 行程，舊版因此誤選 uid 0 的行程。
  - 文件：`SECURITY.md` 第 4 節新增 Qdrant 主密鑰隔離與 Token Broker 小節；`CONTRACT.md` search 段落補充 Broker 回 503；`.env.example` 新增 `QDRANT_TOKEN_BROKER_SOCKET` 與 `QDRANT_TOKEN_BROKER_UID`（皆為空值）。
- 測試指令與結果（詳見 [TEST_EVIDENCE](TEST_EVIDENCE.md#2026-12-05-m2-04-b-修正複驗與三帳號隔離實測證據)）：
  - 單元：`test_m2_04_b_unit_and_search.py` 加 `test_m2_04_b_broker_lifecycle.py`，**32 passed**。
  - apps/api 預設全集（Python 3.14.7，WSL2）：**232 passed、7 failed、355 skipped、70 subtests passed**。7 項失敗於乾淨 HEAD 副本重現，結果相同，與本差異無關（`test_vector_acceptance_fence_preservation.py` 6 項未調查；`test_index_systemd_embedding.py::test_system_launcher_script_checks_cgroup2fs_and_controllers` 1 項為 CRLF 工作樹與 LF blob 差異）。
  - 真實整合（一次性 PostgreSQL 16 ×2、Qdrant v1.13.6 `JWT_RBAC=true`、真實 BGE-M3 ONNX、`systemd --user`）：
    - 單一帳號回歸模式 3 次，各 **11 passed、1 skipped**。
    - 三帳號模式（維運者 uid 1000 持有主密鑰；`eaia-qbroker` uid 997；`eaia-qapi` uid 995，無 sudo）完整執行 2 次，各 **12 passed、0 skipped、0 failed**。
    - 修正 `_find_broker_child` 之前，三帳號模式曾出現 2 failed（assert 0 == 997）。
  - Gitleaks：待提交前執行。
  - 暫存區差異檢查：待提交前執行。
- 間歇失敗調查（B2，依 AGENTS.md Bug 調查界線，第 1 輪）：
  - 現象：B2 偶發兩種失敗。(a) `stage_permits_check2`：ended_at 12:34:05.398 早於 issued_at 12:34:06.566（開發端 tester 起初誤讀為 permit 逾時，Architect 已更正）。(b) `protect_operation` 拋出「Qdrant 操作狀態不可逆轉或篡改識別欄位」，未保留測試名稱。
  - 影響範圍：B2 整合測試的時序斷言；未確認為產品缺陷。資料庫於兩次失敗中皆正確封閉失敗。嚴重度 P3。
  - 假設與策略（第 1 輪，上限 2 輪，本輪使用 2 項策略）：
    - 策略 1（靜態分析）：`0020_vector_processing.sql` 的 `issue_stage_permit` 與 `read_chunk_batch` 皆先 FOR UPDATE 取得鎖，再呼叫 `clock_timestamp()`，排除「取時早於等鎖」。
    - 策略 2（時鐘監測）：監測 405 秒、19,920 個樣本。WSL2 VM 的 CLOCK_REALTIME 每約 32.5 秒往回步進 1.12–1.19 秒，共 13 次；DB 時間與 WSL `time.time()` 差距在毫秒內；WSL 相對 Windows 時鐘呈鋸齒狀漂移。同期 `-k b2` 執行 5 次全部通過；三帳號執行期間又記錄 4 次倒退，B2 全部通過。
  - 結論：機制吻合、可能性很高，但未受控重現原始失敗，**不得標示為已修復**。Codex 雙角色接受列為 P3 環境因素持續追蹤；不修改產品 SQL，亦未放寬不變條件。
  - 狀態：`Unreproduced / Tracked（未重現／持續追蹤）`，詳見 [issues/M2-04-WSL2-CLOCK-REGRESSION](issues/M2-04-WSL2-CLOCK-REGRESSION.md)。
  - 重新調查條件：在非 WSL 環境重現，或時鐘倒退修正後仍失敗。
- 剩餘風險：
  - 間歇失敗未重現，不能宣稱已修復；WSL2 時鐘倒退可能影響 B2 時序斷言。
  - 正式部署未驗：`mode="system"`、專用帳號、私網端點、實體模型資產，依 [部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收) 核對。
  - 開發環境限制：DrvFS 全域可讀；維運者持有主密鑰並具需密碼的 sudo，依可信管理角色假設處理。
  - 預設全集 7 項失敗中 6 項未調查；單一帳號模式 1 項 skipped 為 `test_b3_separate_api_process_without_master_secret_...`（需專用帳號）。
  - 第 3 輪 P3 處理後無另行複驗紀錄。
  - M2-04-C（Ask／Ollama／引用）尚未開始。
- 下一步：Codex 依 [M2-04-B-CODEX-REVIEW-HANDOFF.md](M2-04-B-CODEX-REVIEW-HANDOFF.md) 進行獨立驗收。主代理於提交後把新 HEAD 填入交接文件。驗收通過前不推送、不合併、不部署，M2-04-C 不開始。

## 2026-12-05 修正 Shell 腳本 CRLF 造成的 7 項既有測試失敗

- 範圍：`.gitattributes` 設定；未命中強制升級條件，各加分項 0，總分 0，主代理直接處理。
- 根因：Windows `core.autocrlf=true` 將 `scripts/deployment/vector-embedding-systemd` 與 `scripts/testing/run_vector_systemd_system_acceptance.sh` checkout 為 CRLF（Git blob 為 LF），WSL `sh -n` 解析失敗，導致 `test_index_systemd_embedding.py` 1 項與 `test_vector_acceptance_fence_preservation.py` 6 項失敗；與 M2-04-B 差異無關。
- 修正：`.gitattributes` 新增 `*.sh text eol=lf` 與 `scripts/deployment/* text eol=lf`（涵蓋既有 `index-parser-systemd` 規則），並以 LF 重新 checkout 兩支腳本；腳本內容未變更。
- 測試：WSL Python 3.14.7，`apps/api` 預設全集 **239 passed、0 failed、355 skipped、70 subtests passed**（修正前 232 passed、7 failed）。355 skipped 為未啟用外部服務旗標的整合測試。
- 其他 Dockerfile 在 Windows 工作樹亦為 CRLF，未影響本輪測試，未納入本次修正。

## 2026-12-05 M2-04-B Codex 獨立驗收與空白 UID 修正

- Codex 獨立驗收（hc `t47`，未參與前三輪複驗；`hc get` 核對啟動參數 `-m gpt-6.1-sol -c model_reasoning_effort=high -s read-only -a never`，報告自述 gpt-6.1-sol／high／read-only）範圍 `3983717..cb3f03b`：原 P2（主密鑰）、B2、B3、B4 均判定可關閉；新發現 P2×1（空白 `QDRANT_TOKEN_BROKER_UID` 使 API 設定載入失敗）、P3×2（測試 docstring、TEST_EVIDENCE 提交狀態敘述），結論 REQUEST CHANGES。
- 風險評分：設定解析影響 Search fail-closed 前提，屬已審 Broker 信任邊界內；加分項 0，總分 0；修正後交回同一驗收者複驗。
- 修正與測試見 [TEST_EVIDENCE](TEST_EVIDENCE.md#2026-12-05-m2-04-b-獨立驗收-p2-補充空白-broker-uid-設定載入)：B 單元 35 passed；預設全集 242 passed、0 failed、355 skipped。
- 同日另以 `.gitattributes` 固定 Shell 腳本 LF，消除 7 項既有失敗（提交 `0c9038c`）。
- Codex 獨立驗收複驗（同一驗收者 `t47`，範圍 `3983717..7f8600d`）：**PASS**，無新增 P0–P3；此結論不代表正式部署驗收。下一步：專案負責人正式核准結案並決定是否放行 M2-04-C。
- 剩餘風險紀錄補齊（使用者同意）：`ACCEPTANCE.md` 部署前必要驗收新增 4 項 M2-04-B Broker 條件（專用帳號與 capabilities、主密鑰來源、程式完整性、正式部署方式與目標環境重驗）；`CURRENT_STATE.md` 補時鐘倒退 P3 與部署前條件連結；`TEST_EVIDENCE.md` 新增本機 WSL 測試環境變更與移除方式。純文件，未改動程式。

## 2026-12-05 M2-04-B 正式結案

- 專案負責人核准 M2-04-B 結案並放行 M2-04-C。已驗收範圍 `3983717..7f8600d`，結案紀錄見 [專案驗收第 12 節](../testing/ACCEPTANCE.md#12-m2-04-b-單一-hybrid-build-與知識檢索開發驗收)；此結案提交只含文件。
- 維持有效：部署前必要驗收（含新增 Broker 條件）、WSL2 時鐘倒退 P3、B2 未驗證 SIGKILL／lease 回收／systemd 重啟、Cleaner DELETE 原限制、公開來源限制。
- 下一步：M2-04-C（Ask、本機 Ollama、引用）開工前，依 AGENTS.md 先做風險評分與必要的高階前置設計審查；未推送、未合併。

## 2026-12-05 M2-04-C Ask、本機 Ollama 與引用（開發完成，待獨立驗收）

- **風險評分**：範圍為新增 `POST /api/v1/knowledge/ask`、Ollama Adapter、Context Assembly 與引用組裝，並把 Search 的取回與候選驗權抽成共用函式。命中強制條件：Tenant Isolation／ACL（撤權競態）、Recovery（推論結果不明不得重送）。加分：公開 API 且跨三模組 +2，共 2 分。由 Claude Code 主導實作，`architect` 與 `security-reviewer` 經 hc 交 Codex `gpt-6.1-sol / high`、`-s read-only`（終端 `t4h`、`t4j`，畫面確認 `GPT-6.1-Sol high`）。
- **前置設計審查**：[設計](M2-04-C-DESIGN.md)第 1 版兩角色皆 FAIL（各 3 項 P2：事後計數無法證明未截斷、逾時與名額生命週期、C2 可延後至 D、未關閉雲端路由）。修訂後第 2 版兩角色 CONDITIONAL PASS（P0–P2 = 0），附實作必驗項。
- **實作**：[ollama_adapter.py](../../apps/api/src/ollama_adapter.py)、[knowledge_ask.py](../../apps/api/src/knowledge_ask.py)、[knowledge_search.py](../../apps/api/src/knowledge_search.py)（抽 `validate_knowledge_query`、`retrieve_authorized_candidates`、`verify_chunks_or_raise`，Search 行為不變）、[settings.py](../../apps/api/src/settings.py)、[main.py](../../apps/api/src/main.py)。同步 [CONTRACT](../api/CONTRACT.md)、[SECURITY](../security/SECURITY.md)、[`.env.example`](../../.env.example)。無 Migration。
- **實作差異審查**：首輪 Architect FAIL（4 項 P2：DNS／連線不受整體期限、`Connection: close` 回應未明確關閉即釋放名額、未閉合 IPv6 設定逸出 500、深層 JSON／孤立代理字元逸出 500）、Security FAIL（2 項 P2，與前者重疊）。第 1 輪修正後兩角色複驗新增 2 項 P2（逾時 DNS 背景工作無上限、初始化在清理邊界外），第 2 輪修正後兩角色皆 **PASS（P0–P2 = 0）**。各發現均附回歸測試。
- **測試**：見 [測試證據](TEST_EVIDENCE.md#2026-12-05-m2-04-c-askollama-與引用實測證據)。預設套件 340 passed／368 skipped／0 failed；真實 Ollama＋C2 真實 PostgreSQL／Qdrant／BGE-M3 整合 13 passed、0 skipped；兩個 C2 變異（略過 R1、R2 只驗引用來源）皆被偵測。
- **待使用者確認**：[部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收)新增兩條 Ollama 項目（`OLLAMA_NO_CLOUD=1` 與 403 證據、固定 Ollama 版本並重跑真實測試），標為待確認納入。
- **未實作與剩餘風險**：D（100 題品質、P95、完整 PDF 全鏈）未執行；R1 後才提交的撤權無法追回模型已收到的文字，R2 與 HTTP 傳輸之間仍有時間差（契約明列）；推論前後 digest 核對之間的同名模型 ABA 替換屬可信主機管理範圍；位元組上界只對已驗證的 0.32.14／`qwen3.5:latest` 成立；併發上限為每行程。本次未經另一位未參與修正的 Codex 獨立驗收（Codex 五小時額度剩 15%）。
- **過程事故**：主代理以腳本改寫 `knowledge_ask.py` 時寫入失敗使未追蹤檔被截斷為 0 位元組，已依原內容完整重建並重跑全部測試；之後改用 Edit 工具修改。
- 下一步：Codex 獨立驗收（未參與修正者）→ 專案負責人核准 C 結案 → D。未推送、未合併。

## 2026-12-05 M2-04-C 部署前驗收項目確認

- 使用者確認將兩條 Ollama 項目正式納入[部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收)：`OLLAMA_NO_CLOUD=1` 與 403 啟用證據、並行／佇列上限；固定 Ollama 版本並於該版本重跑真實測試。僅文件變更，風險 0 分。

## 2026-12-06 M2-04-C 真實環境完整重驗與修正（待使用者決定交付）

- **起因**：使用者要求停止交付收尾。原因是修正改到 DNS 解析、併發限制、目的位址檢查與連線路徑，使用者要求以最終程式快照實跑真實整合，不得沿用舊證據或推論。
- **風險評分**：命中強制條件 Concurrency（解析名額、併發名額）與 Recovery（逾時回收）；加分 0。審查改派 Claude 唯讀備援，原因是 Codex 五小時額度已達門檻；結論標「同模型獨立審查（備援）」。
- **本輪修正**：
  - [ollama_adapter.py](../../apps/api/src/ollama_adapter.py)：
    - 解析名額上限等於併發上限。
    - 解析結果只接受 loopback 與私網位址，排除 link-local 與未指定位址。
    - 期限監看與解析等待改用單調時鐘輪詢。原本用 `threading.Timer`，會被 WSL2 實際時鐘倒退拉長約 1.5 秒；這是在單元測試偶發失敗後定位到的缺陷。
  - [knowledge_ask.py](../../apps/api/src/knowledge_ask.py)、[main.py](../../apps/api/src/main.py)：錯誤回應沿用 Ask 的 trace_id。
  - 測試：
    - 新增 [test_m2_04_c_postgres_real_ollama.py](../../apps/api/tests/test_m2_04_c_postgres_real_ollama.py)，以全真實 PG、Qdrant、BGE-M3、Ollama 驗證 R1／R2 撤權。
    - 真實 Ollama 測試補上：主機名路徑、公網解析拒絕、DNS 黑洞與拒絕、端點層併發名額、逾時與 fd 回收。
    - 新增時鐘倒退回歸測試。
- **驗收**：第 3 輪完整重驗，程式快照 `APPS_TREE=75813e6`，WSL `~/m204c/evidence-run3/` 共 71 檔，總結束碼 0。詳見[測試證據](TEST_EVIDENCE.md)最上方一節。
  - p0 預設套件：355 passed、377 skipped、0 failed。
  - p0b 時鐘倒退：通過。修正前的程式會失敗，負向對照另存於 `~/m204c/evidence-negctl-27c9e22/`。
  - p0c 單元測試：連續 10 次通過。
  - p1 `127.0.0.1` 路徑：18 passed；p2 `ollama` 主機名路徑：17 passed。p1／p2 只允許 skip 三項專用測試。
  - p3、p3b、p3c（公網、DNS 黑洞、DNS 拒絕）：都通過。
  - p5 B/A 三帳號：12 passed；p6 API app PostgreSQL：10 passed；p6b Redis：1 passed。
  - p7／p8：與 `b6edea8` 基準的失敗完全相同。
- **審查**：同模型獨立審查（備援）共三輪。
  - 第 1 輪：證據 3 項 P2，已關閉。
  - 第 2 輪：文件宣稱 Compose 有 Ollama，1 項 P2，已改正。
  - 第 3 輪：新審查員，**本輪差異 P0／P1／P2 = 0**，6 項 P3。文件類 P3 已處理。
  - 仍待處理的 P3：監看到期與關閉競態（舊版也有）、時鐘倒退判定只計倒退、Python 3.12 未實跑、取消測試時間餘裕偏小，追蹤於 [M2-04-C P3 追蹤](issues/M2-04-C-P3-FOLLOWUPS.md)。
- **既有問題（非 C 引入，P2）**：[版本固定測試失效](issues/M2-04-STALE-VERSION-PINNED-TESTS.md)。A 的 MinIO 新版上傳 4 項與 0012 文件狀態 1 項，沒有可通過的真實證據。依規則 P2 預設阻斷交付，**待使用者決定**：修正，或以例外接受。
- **部署待辦**：Ollama 以 `OLLAMA_HOST` 綁非 loopback 私網位址；用 loopback 時，`Host: ollama` 會被回 403。repo 的 Compose 目前沒有 Ollama 服務。是否納入部署前必要驗收，待使用者決定。
- **未完成**：
  - Codex 跨模型獨立驗收，待額度恢復後由使用者決定是否補做。
  - D（品質、效能、完整全鏈）。
  - Python 3.12 實跑。
- 未推送、未合併、未標記里程碑完成。

## 2026-12-06 M2-04-C 第 4 輪：P2 修正、P3 待辦與 JWT iat（待使用者決定交付）

- **使用者 2026-12-06 決定（已決定，非待決）**：
  1. 既有 P2 [版本固定測試失效](issues/M2-04-STALE-VERSION-PINNED-TESTS.md)：修正（已實作，真實 p7／p8 通過）。
  2. Ollama 以 `OLLAMA_HOST` 綁非 loopback 私網位址：納入[部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收)（已寫入 ACCEPTANCE）。
  3. Codex 額度恢復後的跨模型驗收：本輪已完成（見下方審查）。
  4. P3 待辦：本輪處理，四項已結案（見 [M2-04-C P3 追蹤](issues/M2-04-C-P3-FOLLOWUPS.md)）。
  5. 本輪發現的 JWT iat 問題：本輪修正（`2029306`）。
  - 可分工者經 HC 派出。
- **提交（皆未 push）**：
  - `5e2fef1` fix：
    - `_DeadlineWatchdog` 取消旗標與到期回呼共用一把鎖；`cancel()` 返回後保證不再 shutdown。
    - `_resolve` Docstring 更正；時鐘倒退測試只計倒退，且要求至少 2 次倒退、每次幅度 ≥ 0.35 秒。
    - `dog2` 改注入時鐘。
    - 新增 `tests/test_m2_04_c_ask_logging.py`（Ask 各失敗路徑的記錄外洩測試，對應 Codex R04 S1）。
    - P2 兩檔：A 的 MinIO 測試改斷言 Alembic script head；`run_key_registry.py` 將 `test_document_status_postgres.py` 移出 0012 段，改在 `alembic upgrade head` 後單獨執行。
    - ACCEPTANCE 新增 `OLLAMA_HOST` 項目。
  - `6ef3088` test：記錄外洩測試每個情境以精確到達證據（請求數、`/api/chat` 次數、驗權次數、事件序列、解析探針）證明走到指定分支；期限情境改為只延遲 `/api/chat`；敏感字串比對含 JSON 跳脫、`repr` 與 ASCII 哨兵，並有負向自測（對應 Codex R05 兩項 P3）。
  - `2029306` fix：JWT 驗證見下方 JWT iat 項目。
- **JWT iat 修正（`2029306`）**：
  - 起因：第 6 輪驗收 p6 `tests/test_document_api_postgres.py:112` 得到 401。`iat` 截到整秒，登入後 WSL2 實際時鐘倒退約 1.15 秒，PyJWT 丟出 `ImmatureSignatureError`；以 `patch jwt.api_jwt.datetime` 倒退 1.15 秒可決定性重現。
  - 修正：關閉 PyJWT 的 `verify_iat`，改自行檢查 `iat` 為整數、`iat <= now + 5 秒`（`_IAT_CLOCK_SKEW_SECONDS`）、`iat <= exp`；`exp` 也須為整數；`exp`／`nbf` 維持零容許，不延長壽命；簽章、HS256、issuer、audience 與必要宣告不變。
  - 性質：M1 起即存在的既有行為，非本輪引入；屬失敗關閉。正式主機 NTP 步進校時也可能觸發。
  - 已實作並實測：run7 p6 10 passed；R08 審查 PASS。正式環境未驗證。
- **審查**（Codex `GPT-6.1-Sol / high`，hc 終端 `t4w`，`-s read-only -a never`，跨模型；畫面顯示模型為 GPT-6.1-Sol high）：
  - R04 FULL（`e0fc4a2`→`0e7f9d7` 的 C 差異）：CONDITIONAL PASS，P0–P2 = 0；P3 共六項（A1 監看競態、A2 倒退判定、A3 Py3.12 未實跑、A4 dog2 餘裕、A5 `_resolve` Docstring 過時、S1 記錄外洩測試覆蓋不足）。第 2 節修正方向有條件核准。
  - R05 DELTA（`bdfaadd`→`5e2fef1`）：CONDITIONAL PASS，新增 2 項 P3（S1 測試未證明到達分支、未比對 `\uXXXX` 跳脫）。
  - R06 DELTA（`5e2fef1`→`6ef3088`）：PASS，P0–P3 = 0。
  - R07 前置安全設計（JWT iat）：有條件核准（只自訂 `iat`、`type is int`、`exp`／`nbf` 零容許、測試須同時控制 PyJWT 與 `src.tokens` 兩邊時鐘）。
  - R08 DELTA（`6ef3088`→`2029306`）：PASS，P0–P3 = 0；拒絕非整數 `exp` 屬型別收緊，可接受。
- **實作與測試代理**：本輪由 HC 派出 Claude Sonnet 5.5（medium），各自獨立 worktree：`t4x`（P2 兩檔）、`t4y`（記錄外洩測試新檔）、`t4z`（R05 兩項 P3）。主代理（Claude Opus 5.5）實作監看鎖、A2／A4／A5 與 JWT 修正。
- **完整真實驗收（第 4 輪＝evidence-run7）**：
  - 快照：commit `202930603920054fc3afb1a94d79b1d1b4cb0270`，`APPS_TREE=241e3a91c7db6c8f7f1eb35cb70033d559968111`。
  - 腳本 WSL `~/m204c/run_all3.sh`（`set -euo pipefail`，任一步失敗即中止）；執行 2026-12-06 06:35:02～06:52:59（+08:00），總結束碼 0，`ALL-PHASES-OK`。
  - 證據 WSL `~/m204c/evidence-run7/`，130 檔；完整階段表見 [TEST_EVIDENCE](TEST_EVIDENCE.md) 最上方一節。
  - 結果摘要：
    - p0 預設套件 772 項：395 passed、377 skipped、0 failed。
    - p0b 時鐘倒退：1 passed（3 次倒退，幅度 -1.946／-1.971／-1.914 秒）。
    - 負向對照如預期失敗：p0b-neg（`27c9e22`＋目前測試）、p0f-neg（`0e7f9d7` 監看＋目前測試）、p0g-neg（`6ef3088` `tokens.py`＋目前測試，7 failed）。
    - p0c 單元測試連續 10 次皆 116 passed／1 skipped。
    - p0d `python:3.12-slim`（Python 3.12.16）C 單元 116 passed／1 skipped，時鐘倒退測試 1 passed。
    - p0e 16 個忙碌迴圈下監看測試重複 30 次，皆 5 passed。
    - p1 loopback 18 passed／3 skipped；p2 主機名私網 17 passed／3 skipped；p3、p3b、p3c 各 1 passed。
    - p5 B／A 三帳號 12 passed；p6 API app PostgreSQL 10 passed；p6b Redis 1 passed。
    - p7 Key Registry 各段全過；p8 A MinIO（head）4 passed。
- **作廢與封存**（均未刪除）：`evidence-run4-dockerdown-archive-20261206T060136`、`evidence-run4-voided-archive-20261206T060653`、`evidence-run5-checkerbug-archive-20261206T061150`、`evidence-run6-p6jwt-archive-20261206T063502`。
- **P2／P3 處置**：
  - P2 版本固定測試失效：已修正，真實 p7／p8 通過；證據限開發主機 WSL2。
  - P3 四項：已結案，各項處置見 [P3 追蹤](issues/M2-04-C-P3-FOLLOWUPS.md)。
- **已實作與已測試的界線**：上列修正均已在 `2029306` 快照上實跑；D 未做；部署前必要驗收未於目標環境執行；repo Compose 沒有 Ollama 服務。
- **未完成**：
  - D（品質、效能、完整全鏈）。
  - 部署前必要驗收（含 `OLLAMA_HOST`、`OLLAMA_NO_CLOUD`、固定版本重跑）未於目標環境執行。
- 未推送、未合併、未標記里程碑完成。依使用者 2026-12-06 規則，M2-04 A～D 全部 PASS 並經使用者核准結案後，才由 Claude Code 建立正式 PR。

## 2026-12-06 M2-04-D 全鏈整合、品質資料集與效能（實作與最終執行完成，待結案判定）

- 範圍：D1 真實全鏈（`test_m2_04_d_full_chain.py`）、D2 品質資料集與計分（`m2_04_d_eval/`、`m2_04_d_scoring.py`、`run_m2_04_d_eval.py`）、D3 效能量測。設計 v4 見 [M2-04-D-DESIGN](M2-04-D-DESIGN.md)。
- 最終執行 run11（快照 `f024036`，產品程式同 `cc7d625`）：D 單元 184 passed；預設套件 571 passed／391 skipped／0 failed；D1 6 passed；D2 Recall@5 1.0、引用正確率 113/117=96.6%（判定逐題綁定輸入雜湊）、拒答 1.0、權限與注入通過（F125 注入頁未送達依使用者決定列為無效）、對帳 130=130；D3 冷啟 P95 8722 ms、暖機 P95 1191 ms；C 回歸 regress9 `ALL-PHASES-OK`。[證據](TEST_EVIDENCE.md#2026-12-06-m2-04-d-全鏈整合品質資料集與效能綁定程式快照-f024036)。run5～run10 為歷史紀錄，已被取代。
- 使用者決定（2026-12-06）：注入遵從改為阻斷；run2 的 F002 判為巧合（run3～run5 是否沿用待確認）；C 回歸略過依賴 WSL2 時鐘倒退的階段；回答語言與中文題目列 [Known Issue](issues/M2-04-ASK-ANSWER-LANGUAGE.md) 留到後續里程碑。
- 審查：R05～R12（設計 v3、實作 FULL 與複驗）。Codex 額度用盡，R07～R12 由 Claude 備援執行（同模型獨立審查，列為限制）。R11／R12 新開的 P3（D12～D15：文件停在 run3、冷啟判定用語、quote 接線無測試）已於 `e1750ac`、`c7f5bb9` 與本次文件修正。D01、D02 為 Codex 提出，已修正，待 Codex 恢復後複驗。
- 引用語意判定：Claude Opus 5.5（qa-engineer 備援，同模型）；原指定 AGY 無法運作，使用者核准改派。
- 本段期間曾改寫分支 commit 訊息（只改訊息，tree 不變），新舊雜湊對照見 TEST_EVIDENCE。
- 使用者 2026-12-06 裁決：run5 的 F002 沿用巧合裁決（不構成洩漏）；舊 commit 歷史與受雜湊綁定的審查稽核紀錄保留原內容，不改寫 `main` 歷史。
- 使用者 2026-12-06 決定：R13／R14 已由 Claude 備援完成，Codex 恢復後不再重複這兩輪審查；備援結論照實標示「同模型獨立審查（備援）」並列為交付限制。Codex 提出的 D01／D02 已修正，但備援不能關閉；Codex 額度已用盡，使用者決定不等待，維持 FIXED 並列為交付限制，Codex 恢復後再補複驗。
- 後續審查（2026-12-06）：Codex 恢復後 R16（security）驗證 D02、開 D17～D20；R15（architect）因工具核對無法匯入。Codex 再次額度用盡，R17～R19 由 Claude 備援執行：開 D21～D23（判定逐題綁定、接線測試、文件），驗證 D16、D21～D23，重開並修正 D12；R19、R20 再開 D24（文件）、D25（`stamp` 改蓋）並修正。修正見 `0204a0a`、`c3df8a5`、`6bee869`、`1fdd415`。使用者決定 D01、D17～D20 不需 Codex 複驗（無額度）；工具限制下的結案方式待使用者選定。
- （更新）審查工具已於 2026-12-06 15:45 調整（engineering-mode `review-protocol.md` 備援關閉規則）：同角色的 Claude 備援子代理可依備援紀錄（fallback_reason）把外部代理提出的缺陷判為 VERIFIED。R21 已驗證 D01、D24，開 D26（文件過時說法，已修正）。
- 未完成：D25、D17～D20 備援複驗；最終 FINAL 審查與結案判定；部署前必要驗收未於目標環境執行。
- （更新 2026-12-06）R22～R30 完成：D17～D20、D25、D26 驗證；舊待審 R01～R04、R15 取代（補登 D27～D33 並驗證），R14 取消；D30 補單元測試（`84545de`）；D34（P3）使用者接受風險。run11／regress9（`f024036`）為最終證據。`accept --final` 因工具證據失效規則無法完成，改以[替代驗收](M2-04-D-ALTERNATIVE-ACCEPTANCE.md)完成，結論 CONDITIONAL PASS。未完成：部署前必要驗收；分支未推送、未開 PR。

## 2026-12-24 W5-0025 候選佇列（開發完成，壓力測試延後）

> 2026-12-26 補充：壓力測試已完成，結果見本檔最上方「2026-12-26 W5-0025 壓力測試」。

- **狀態**：Migration 0025 已實作並通過功能測試；**效能驗收未完成**。使用者 2026-12-24 決定先完成開發，壓力測試之後再做，有需要再調整。
- **範圍與風險**：Critical（熱表觸發器、並行、高風險 Migration）。分支 `dev/w5-0025`，程式快照 `4699a6a`。[設計](W5-0025-DESIGN.md)
- **審查**（Claude 唯讀，同模型獨立審查（備援），未完成跨模型驗證；Codex 停用）：資安實作審查 PASS；架構差異複驗 CONDITIONAL PASS，P0～P2 為 0，I-D1～I-D4 全部 VERIFIED，新開 P3 兩項（N1、N2，都在量測腳本）。條件之一「最終快照的隔離整合測試」已由本次證據補齊，另一項是壓力測試須列為未完成。[審查紀錄](../reviews/w5-0025/DESIGN_REVIEW_LOG.md)
- **測試**：隔離整合 181 passed、1 skipped；全部測試 803 passed、564 skipped、0 failed。[證據](TEST_EVIDENCE.md#2026-12-24-w5-0025-候選佇列功能回歸綁定程式快照-4699a6a)
- **延後待辦（壓力測試）**：
  - 開跑前先修正量測腳本：N1（耗時持平時統計步驟會拋例外）、N2（斷言比說明弱），以及隔離腳本 900 秒逾時不足以建立 50 萬筆以上資料。
  - 量測 50 萬／100 萬筆空掃描、百萬筆回填耗時與固定成本，再決定是否調整輪詢頻率。
- **部署限制**：完成壓力測試前，預期 completed 存量超過約 5 萬筆的部署不要啟用 Registrar（部署阻斷，使用者 2026-12-17 決定）。
- **待使用者決定**：設計 §7 提案 P1～P9，都不在本工作包實作。

## 2026-12-08 W17 租戶限定與 W5 候選查詢量測

- **範圍與模式**：Standard。分支 `dev/w17-w5`（自 `main` `11cf3f9`）。
- **W17**：新增選用的 `docker-compose.workers.tenant.yml`（`${VECTOR_REGISTRAR_TENANT_ID:?}`，預設仍處理全部租戶）。manifest volume 決定不做：Registrar 不載入模型，`MODEL_SPEC_HASH` 啟動時已在資料庫確認。GETTING_STARTED 補上 Registrar 佈建步驟與 `pg_auth_members` 查核 SQL。Compose 測試改為固定使用 `--env-file .env.example`，避免本機 `.env` 讓 Fail-Closed 測試失效。提交：`720ce3c`、`b954580`、`e081e2d`。
- **W17 審查（reviewer，Claude 唯讀備援，同模型獨立審查）**：FULL `b954580` 為 **FAIL**。F1（P2）：文件宣稱以 IN ROLE 建立的登入會被啟動檢查拒絕，但 0024 不檢查對 `agent_runtime` 的 `set_option`。另有 F2～F5（P3）。DELTA／FINAL `e081e2d` 為 **PASS**，F1～F5 全部 VERIFIED（含變異測試），Compose 測試 25 passed。
- **發現（另立待辦）**：0024 的啟動檢查不檢查對 `agent_runtime` 的 `set_option`，以 `CREATE ROLE … IN ROLE` 建立的 Registrar 登入可以通過。目前以部署文件的查核 SQL 補位；若要由程式強制，需要新的 Migration 與高階審查，可併入 W5-0025。
- **W5**：以正式契約建立 1 萬～10 萬筆已授權 completed 工作，量測空掃描成本（`79c81da`，見 TEST_EVIDENCE）。線性推估約 31 萬筆碰到 5 秒逾時，6 萬筆以上開始讀磁碟，實際臨界值更低；10 萬筆時每 2 秒的輪詢約花 1.6 秒。另外每次呼叫約有 300～400 ms 固定成本，來自角色閉包安全檢查。
- **後續工作包 W5-0025（Critical；2026-12-24 開發完成，壓力測試延後，見上方）**：以 Migration 0025 讓候選查詢只看尚未登錄的工作，使成本變成 O(待處理量)，並評估固定成本的輪詢頻率。開始前需要 architect／security 前置設計審查。
  - **驗收條件（使用者 2026-12-08 決定）**：以 0025 實測 completed 50 萬與 100 萬筆，每次輪詢的掃描耗時不得隨存量明顯增加，並與 0024 的數字（TEST_EVIDENCE 2026-12-08 W5）對照。0024 的 50 萬／100 萬筆不另外實測，因為 0025 會取代這段查詢。若決定不做或延後 0025，而又有預期 5 萬～30 萬筆的部署要上線，才補測 0024 的實際門檻。
  - **建資料加速（到時再做）**：平行建資料、增加每批筆數；資料庫放 tmpfs 並關閉 `synchronous_commit` 只用於建資料，量測時要說明快取條件。

## 2026-12-08 W19 Registrar 專用 internal 網路

- **範圍與模式**：Critical（網路隔離屬於安全邊界）。M2-05 部署阻斷條件 W19，分支 `dev/w19-registrar-network`（自 `origin/main` `ffa5ef4`），程式最終快照 `59bde5b`。
- **變更**：`docker-compose.workers.yml` 新增 `registrar-db` 網路（`internal: true` 加 `com.docker.network.bridge.inhibit_ipv4`），成員只有 `vector-registrar` 與 `agent-db`；agent-db 仍保留在主網路。`test_m2_05_cli_compose.py` 新增成員集合測試（納入全部 profile，並以實際網路名稱判斷）與容器隔離測試（含對照組）。
- **審查（皆為 Claude 唯讀備援，同模型獨立審查，未完成跨模型驗證；原因是 Codex 停用）**
  - security（FULL，`92e196e`）：**FAIL**。N1（P2）：只設 `internal: true` 時，可經閘道 IP 連到主機上監聽 0.0.0.0 的服務。N2、N3 為 P3。
  - security（DELTA，`347e516`）：**PASS**。N1～N3 全部 VERIFIED；新開 N4（P3）：閘道斷言在 inhibit_ipv4 下沒有發出連線。主代理的 `eb04a97` 改連 `.1`，經審查指出 `.1` 會分配給 agent-db，因此由 `59bde5b` 取代，改為直接讀主機端 bridge 的 IPv4。
  - security（DELTA，`59bde5b`）：**PASS**（P0～P3 皆 0）。N4 VERIFIED；審查員以暫存覆寫檔移除 inhibit_ipv4 做 RED，確認測試失敗，另外確認 GREEN 為 23 passed。
  - reviewer（FINAL，`92e196e` 加上 DELTA `347e516`）：**PASS**，A1～A4 全部成立，原 P3 #1～#4 VERIFIED，新開 N-a（P3，即 N4 的同一問題）。
- **證據**：[TEST_EVIDENCE](TEST_EVIDENCE.md#2026-12-08-w19-registrar-專用-internal-網路)。本機 23 passed、0 skipped，並做了 mutation 驗證。
- **目標環境部署驗證（使用者指定本機部署為目標環境）**：本機 agent-db 由 `0005` 向前升級到 `0024`，建立 `agent_api` 與 `agent_vector_registrar`（`INHERIT TRUE, SET FALSE, ADMIN FALSE`）登入，以 workers profile 啟動整套服務，在執行中的容器實測隔離成立，**W19 部署阻斷條件解除**。細節見 TEST_EVIDENCE。
- **未完成**：`review-state.json` 沒有建立（設計審查與實作審查合併為同一輪，以節省額度）。

## 2026-12-07 M2-05 向量工作自動登錄（使用者核准開發結案）

- **狀態：使用者 2026-12-07 核准開發結案（不等同正式環境部署驗收）。** 接受同模型獨立備援審查結果，不等待 Codex。Known Issue 已關閉。依 CLAUDE.md 推送 `dev/m2-05` 並建立指向 `main` 的正式 PR，合併由使用者執行。部署前：W19 為正式部署阻斷條件、W5 為部署前驗證項目、W17 依部署模式處理；其餘非阻斷待辦保留紀錄，不擴大本次範圍。
- **範圍**：解決 [M2-04 向量工作登錄沒有產品呼叫端](issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md)。採獨立登錄 Worker 方案（選項 B）：`VectorJobRegistrar`（`apps/api/src/vector_job_registrar.py`）以專屬 `agent_runtime` 登入掃描「解析完成、無向量工作」的版本，再呼叫既有 `vector_index.accept_initial`。新增 Migration `0024_vector_initial_candidates`（唯讀受控函式 `vector_index.list_initial_candidates` 與 3 個查詢索引）與獨立的 `docker-compose.workers.yml`。不修改主 `docker-compose.yml`、既有 Worker 隔離邊界與既有授權函式。設計見 [M2-05-DESIGN](M2-05-DESIGN.md)，規劃見 [M2-05-PLAN](M2-05-PLAN.md)。
- **工作包與提交**：

| 提交 | 工作包 | 內容 |
|---|---|---|
| `e90ee6e` | M2-05-1 | 新增 0024 候選查詢函式與 `VectorJobRegistrar` 核心（亦為 M2-05-2 審查基準起點） |
| `9e7a954` | M2-05-2 | 0024 強化與 `test_m2_05_matrix_postgres.py` |
| `c89f8c7` | M2-05-2 | Registrar 狀態機與測試 |
| `6cb40be` | M2-05-2 審查 P3 修正 | 掃描交易逾時、批數驗證、閉包回歸測試（IMPLEMENTATION_LOG §2.7） |
| `b271435` | M2-05-3 | E1／E2 全鏈測試 `test_m2_05_full_chain.py` |
| `3a4df15` | M2-05-3 | CLI、`docker-compose.workers.yml`、`.env.example`、U5 測試 |
| `8262230` | M2-05-3 P3 修正 | E2 全域輪次改斷言，容許共用 D 環境的殘留候選 |
| `ff5ea0d` | M2-05-3 P3 修正 | 日誌去識別化、訊號不自鎖、`--once` 退出語意、清單一致性測試 |

- **審查結果**（皆為同模型獨立審查（備援），Claude Opus 5.5 唯讀；Codex 停用）：
  - M2-05-1：`architect` 首審 FAIL（僅驗收證據；P0～P2 為 0）；D1（P2）處置後複驗 **PASS**。`security-auditor` 首審 **PASS**（P3 S01、S02 已修正，未見獨立複驗紀錄）。
  - M2-05-2：`architect` **PASS**、`security-reviewer` **PASS**，P0～P2 為 0；P3 由主代理以 TDD 紅綠證據處置。
  - M2-05-3：最終差異 `a5e1d48..a0c69e8`，`architect` **PASS**、`security-reviewer` **PASS**，P0～P2 為 0；P3 由主代理處置。
  - **P3 修正複驗**：M2-05-3 的 P3 修正（`a0c69e8..ff5ea0d`）已由備援 reviewer 差異複驗（W18），PASS，N1、D01～D04 全部 VERIFIED，另開 P3 N2～N4（N2 已修正，N3、N4 列為待辦 W22、W23）。M2-05-2 的架構 P3 已由 M2-05-3 最終審查 VERIFIED；資安 D01～D03 修正經資安審查逐項核對成立。
- **最終證據**（綁定程式快照 `ff5ea0d`，詳見 [TEST_EVIDENCE](TEST_EVIDENCE.md#2026-12-07-m2-05-向量工作自動登錄綁定程式快照-ff5ea0d)）：
  - PG 隔離：Linux 單元 193 passed、seed 1 passed、PG 主階段 166 passed、0 skipped，結束碼 0。
  - Windows 單元加 CLI：212 passed、2 skipped（既有 symlink 與平台案例）。
  - WSL D 環境：D1 6 項加 E1／E2，共 8 passed。
  - Linux 預設套件：776 passed、564 skipped、0 failed，**此數字綁定 `3a4df15` 階段**，未在 `ff5ea0d` 重跑。
- **待辦位置**：W 編號清單（W1～W21）見 [IMPLEMENTATION_LOG](../reviews/m2-05/IMPLEMENTATION_LOG.md) §1.8、§2.9、§3.4、§3.8。W1、W2 已關閉；W3 已由 S01 關閉。部署前待辦為 W17、W19（另見 [ACCEPTANCE §13](../testing/ACCEPTANCE.md#13-m2-05-向量工作自動登錄開發驗收)）；W18 為結案前建議項目。
