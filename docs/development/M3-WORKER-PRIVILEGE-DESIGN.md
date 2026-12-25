# M3 後續：Agent Worker 權限縮小（第 1 階段）設計

- 狀態：v2（2026-12-25），設計與實作審查 PASS，已實作；最終驗收的權限項目通過，中文題庫未達標，使用者 2026-12-25 決定列為已知問題，以 CONDITIONAL PASS 結案（[驗收](../testing/ACCEPTANCE.md#141-worker-權限縮小第-1-階段)）。已納入第 1 輪資安與架構審查意見（[審查紀錄](../reviews/m3/WORKER_PRIVILEGE_REVIEW_LOG.md)）。使用者已核准開始，並列為正式部署前的必要條件。
- 背景與第 2 階段：見[風險接受與處理方案](issues/M3-WORKER-DB-PRIVILEGE.md)。
- 目標：Worker 登入只屬於 `agent_run_worker`，不再屬於 `agent_runtime`。
- 不做：ERP 簽章移出 Worker（第 2 階段）、變更 API 行為、改寫檢索或授權規則。

## 1. Migration `0027_agent_worker_privilege`（只向前）

沿用 0026 的維護視窗、`1201201` 鎖、單交易與禁止降版。Preflight 改為確認已套用 0026 且 0027 物件不存在；Postflight 沿用 0026 的白名單核對：所有新增與改寫函式（含 `assert_caller`）的擁有者、`SECURITY DEFINER`、`search_path` 與完整授權，以及 `agent_run_owner` 的全部資料表、欄位、Schema 與函式權限。角色成員方面，只要求兩個擁有者角色沒有成員，`agent_run_worker` 可以有既有登入。

**「屬於某角色」一律指 `pg_has_role(登入, 角色, 'MEMBER')`**，涵蓋 `INHERIT FALSE`、只有 `SET` 或 `ADMIN`、以及間接成員。不得用 `USAGE` 判斷互斥，否則這些登入會漏掉，再以 `SET ROLE` 取得權限。

### 1.1 內部函式（`document_publication`，擁有者 `agent_publication_owner`）

| 函式 | 內容 |
|---|---|
| `list_publications_core(t, u, s)` | 0023 `list_authorized_publications` 的內容，只移除 `assert_runtime_caller()` |
| `verify_chunks_core(t, u, s, …)` | 0023 `verify_query_chunks` 的內容，只移除 `assert_runtime_caller()` |

- `SECURITY DEFINER`，固定 `search_path`。執行權只給 `agent_run_owner`（NOLOGIN，且不得有成員），不給 `PUBLIC`、`agent_runtime` 或 `agent_run_worker`。
- 開頭拒絕使用 `SET ROLE` 的連線，以及屬於 `agent_run_owner` 或 `agent_publication_owner` 的登入（superuser 因此也被拒），避免日後誤設成員時可任選身分讀文件。
- 工作階段、使用者、租戶、成員、文件 ACL、發布狀態與鎖定順序的檢查全部留在內部函式，兩條路徑共用同一份，避免日後規則分歧。

### 1.2 既有函式

`list_authorized_publications` 與 `verify_query_chunks` 的簽章、擁有者與授權不變。內容改為：設定逾時 → `assert_runtime_caller()` → 呼叫內部函式。

### 1.3 Worker 專用函式（`agent_ops`，擁有者 `agent_run_owner`，只授權 `agent_run_worker`）

| 函式 | 說明 |
|---|---|
| `list_run_publications(run, lease)` | 回傳欄位與 `list_authorized_publications` 相同 |
| `verify_run_chunks(run, lease, version_ids, chunk_indices, build_ids, revisions, strict_all, point_ids)` | 回傳欄位與 `verify_query_chunks` 相同 |

順序：`lock_timeout` 設為 2 秒（必須在第一個鎖之前）→ `assert_caller('agent_run_worker')` → `lock_lease` → 已要求取消時 `P1210` → 以**該筆執行**的租戶、使用者、工作階段呼叫內部函式。Worker 無法指定身分；租約不符或過期為 `P1211`。

鎖序與 0026 相同：`1201201`（共享）→ 執行列 → `users` → `sessions` → `tenants` → `memberships` → 文件。

`agent_run_owner` 新增 `document_publication` 的 `USAGE` 與兩個內部函式的 `EXECUTE`，沒有新增任何資料表權限。

### 1.4 Worker 登入不得有其他權限

`agent_ops.assert_caller` 增加條件，不符時 `42501`：

- 要求 `agent_run_worker` 時：登入不得屬於自己與 `agent_run_worker` 以外的**任何**角色。只擋 `agent_runtime` 不夠；原本 `assert_runtime_caller` 也會拒絕向量、索引與擁有者等角色，移到 Worker 路徑後不能消失。
- 要求 `agent_runtime` 時：登入不得屬於 `agent_run_worker`。

另外，Worker 登入不得擁有物件或被直接授權（`pg_shdepend` 中 `deptype` 為 `a` 或 `o`）。這項由 Preflight 與 Worker 啟動檢查執行，不放在每次呼叫。

誤授權給 `agent_run_worker` 角色本身時，登入看不出異常，因此 Postflight 與啟動檢查也核對角色：只能有 `agent_ops` 的 `USAGE` 與白名單函式。資料庫層級只禁止 `CREATE`：`CONNECT` 是部署設定，`TEMPORARY` 預設已授給 `PUBLIC`。

授權給 `PUBLIC` 不會記在任何角色名下，因此兩處另以有效權限檢查：Worker 不得直接存取任何資料表、欄位或序列；啟動檢查並確認可執行的函式只有白名單。其他資料庫不在檢查範圍。

Preflight 對所有屬於 `agent_run_worker` 的非 superuser 登入檢查以上條件，不符就中止升級並提示先撤銷。

限制：這些檢查只涵蓋 `agent_ops`，作用是讓錯誤設定無法運作，不是額外的隔離。升級後才被授予兩種角色的登入，仍可直接使用 `agent_runtime` 的權限。

## 2. 應用程式

- `knowledge_auth`：新增 `QueryAuthority` 介面（列出可查文件、核對來源）。
- `knowledge_search.retrieve_authorized_candidates`、`verify_chunks_or_raise`，以及 `knowledge_ask.answer_question`、`_reverify_same`（三處呼叫）增加選用參數 `authority`。未傳入時照舊呼叫 `knowledge_search` 內的兩個既有函式，API 行為與既有測試的替換點都不變。Worker 若漏傳，會因沒有 `agent_runtime` 得到 `42501`，不會放行。
- `agent_store`：新增 `RunAuthority(run)`，呼叫 1.3 的函式：
  - 重用 `knowledge_auth` 的執行與檢查程式：每次呼叫立即提交（執行列鎖不得跨越模型推論），並保留筆數、`point_id` 與 `strict_all` 檢查，以及 `P1204`～`P1207` 的既有例外。
  - 只在外層把 `P1210` 轉為 `RunCancelled`、`P1211` 轉為 `LeaseLost`；兩者都不是 `SQLAlchemyError`，不會被轉成 503。
- `agent_flow._knowledge` 使用 `RunAuthority`。
- `agent_worker.check_database_login`：登入不符 1.4 時拒絕啟動。

## 3. 部署步驟

1. 停止 API 與 Worker（既有維護視窗要求）。
2. `REVOKE agent_runtime FROM <Worker 登入>`，沿用同一個登入，並關閉該管理連線。
3. 執行 `agent-migrate` 升到 0027，再啟動服務。

失敗時交易整筆回滾，仍為 0026；重新授予 `agent_runtime` 即可用舊版 Worker。升級成功後只能向前修正。

## 4. 仍存在的風險

以下都是既有能力，本階段沒有新增，也沒有消除。被入侵的 Worker 仍可：

- **領取新提問**：持續領取佇列中的提問（跨租戶），並以提問者身分讀取其有權看的文件。
- **偽造與轉送結果**：保存任意答案或庫存數字；也能把某租戶的內容寫進另一租戶的執行結果，使後者的使用者讀到。
- **簽發 ERP 唯讀權杖**：任何倉庫（第 2 階段處理）。
- **讀取向量庫**：可向 Qdrant Token Broker 取得**任一租戶** Collection 的短效唯讀權杖，不需要該租戶有提問。向量庫沒有逐字原文，但稀疏向量的索引就是內文的 token 編號，可還原每段用了哪些詞，`content_hash` 也可驗證猜測；這條路徑不受文件權限與發布狀態限制。
- **阻斷服務**：長時間占用 `1201201` 鎖，使 API 的檢索與執行功能逾時。

## 5. 同步修改清單

| 檔案 | 修改 |
|---|---|
| `tests/test_m2_04_b_postgres_qdrant.py`（檢查 `allowed_doc_ids`） | 改查內部函式，並另外斷言原函式呼叫內部函式與 `assert_runtime_caller()`；不得刪除 |
| `tests/test_m2_05_candidates_postgres.py`、`test_m2_05_queue_postgres.py` | 固定 head 改為 0027 |
| `tests/test_m2_04_c_ask_unit.py`（檢索的假函式） | 接受 `authority` 並斷言 API 路徑為 `None`；其他斷言不放寬 |
| `tests/m3_support.py`、`scripts/testing/run_m3_e2e.py`、`run_m3_knowledge_eval.py` | Worker 登入改為單一角色 |
| `tests/test_m3_agent_api_postgres.py`（API 登入具有 Worker 角色時停用功能） | 另建雙角色登入 |
| `docker-compose.agent.yml`、`GETTING_STARTED.md`、`agent_worker.py` 檔頭、`SCHEMA.md`、`SECURITY.md`、`M3-PLAN.md` | 說明改為單一角色 |

## 6. 測試（先寫失敗的測試）

- **權限盤點**：列舉所有非系統 Schema，Worker 登入對資料表、欄位與序列沒有任何權限；可執行的函式只有 `agent_ops` 的七個 Worker 函式與 `public` 的觸發器函式。實際讀 `users` 得到 `42501`。
- **錯誤設定**：只有 `SET`、只有 `ADMIN`、間接成員、其他固定角色 → `assert_caller`、Preflight、啟動檢查都拒絕；直接授權資料表或欄位 → Preflight 與啟動檢查拒絕。正常 API 登入（含 `IN ROLE`）與正常 Worker 登入通過。
- **升級**：已有單一角色 Worker 登入時可由 0026 升到 0027；有錯誤設定時中止並維持 0026。
- **Postflight**：函式擁有者錯誤或多出授權時，升級中止並維持 0026。
- **內部函式**：兩種擁有者角色的成員與 superuser 直接呼叫都被拒。
- **租約**：錯誤、過期、已被接手、已完成、A 的執行配 B 的租約 → `P1211`；要求取消 → `P1210`。鎖被占用時約 2 秒失敗。
- **等價**：以真實已發布文件比對新舊函式，逐欄相同；停用使用者、登出、移除成員、撤銷文件授權、改版後的結果或錯誤碼也相同。
- **併發**：等待執行列或身分資料的鎖期間發生停用、登出、撤銷文件授權、取消 → 不回傳文件。
- **跨租戶**：以有效租約帶入其他租戶或無權文件的版本 → `strict_all=false` 為空、`true` 為 `P1207`。
- **流程**：以單一角色登入、真實 PostgreSQL 與假的向量庫及模型執行 `RunFlow`：
  - 正常完成（含語言重試）時，所有驗權都使用新函式。
  - 各核對點取消 → `cancelled`；失去租約 → `lease_lost`；撤銷文件 → `KNOWLEDGE_CONTEXT_CHANGED`。
  - 送出前取消或撤權時，模型收到零次請求。
- **最終快照回歸**（不得略過）：M2-04-A、B（含 `TEST_OLD_0022_ADMIN_URL`）、C、D 全鏈；M2-05 全鏈與隔離腳本；M3 整合、瀏覽器操作與中文題庫（含 `agent`）。
