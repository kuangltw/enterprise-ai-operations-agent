# M3 後續：Agent Worker 權限縮小（第 1 階段）設計

- 狀態：v1（2026-12-25）。使用者已核准開始，並列為正式部署前的必要條件；實作前須通過資安與架構設計審查。
- 背景與第 2 階段：見[風險接受與處理方案](issues/M3-WORKER-DB-PRIVILEGE.md)。
- 目標：Worker 登入只屬於 `agent_run_worker`，不再屬於 `agent_runtime`。
- 不做：ERP 簽章移出 Worker（第 2 階段）、變更 API 行為、改寫檢索或授權規則。

## 1. Migration `0027_agent_worker_privilege`（只向前）

沿用 0026 的維護視窗、`1201201` 鎖、Preflight／Postflight 與禁止降版。

### 1.1 內部函式（`document_publication`，擁有者 `agent_publication_owner`）

| 函式 | 內容 |
|---|---|
| `list_publications_core(t, u, s)` | 0023 `list_authorized_publications` 的內容，只移除 `assert_runtime_caller()` |
| `verify_chunks_core(t, u, s, …)` | 0023 `verify_query_chunks` 的內容，只移除 `assert_runtime_caller()` |

- `SECURITY DEFINER`，固定 `search_path`。執行權只給 `agent_run_owner`（NOLOGIN，且不得有成員），不給 `PUBLIC`、`agent_runtime` 或 `agent_run_worker`。
- 工作階段、使用者、租戶、成員、文件 ACL、發布狀態與鎖定順序的檢查全部留在內部函式，兩條路徑共用同一份，避免日後規則分歧。

### 1.2 既有函式

`list_authorized_publications` 與 `verify_query_chunks` 的簽章、擁有者與授權不變。內容改為：設定逾時 → `assert_runtime_caller()` → 呼叫內部函式。

### 1.3 Worker 專用函式（`agent_ops`，擁有者 `agent_run_owner`，只授權 `agent_run_worker`）

| 函式 | 說明 |
|---|---|
| `list_run_publications(run, lease)` | 回傳欄位與 `list_authorized_publications` 相同 |
| `verify_run_chunks(run, lease, version_ids, chunk_indices, build_ids, revisions, strict_all, point_ids)` | 回傳欄位與 `verify_query_chunks` 相同 |

順序：`assert_caller('agent_run_worker')` → `lock_lease` → 已要求取消時 `P1210` → 以**該筆執行**的租戶、使用者、工作階段呼叫內部函式。Worker 無法指定身分；租約不符或過期為 `P1211`。

鎖序與 0026 相同：`1201201`（共享）→ 執行列 → `users` → `sessions` → `tenants` → `memberships` → 文件。

`agent_run_owner` 新增 `document_publication` 的 `USAGE` 與兩個內部函式的 `EXECUTE`，沒有新增任何資料表權限。

### 1.4 兩種角色互斥

`agent_ops.assert_caller` 增加條件：登入同時屬於 `agent_runtime` 與 `agent_run_worker` 時一律拒絕（`42501`）。這使設定錯誤在資料庫就失敗，不依賴 Worker 自行檢查。

Preflight 若發現非 superuser 的登入同時具有兩種角色就中止升級，並提示先撤銷 `agent_runtime`。

## 2. 應用程式

- `knowledge_auth`：新增 `QueryAuthority` 介面（列出可查文件、核對來源）與預設實作 `MemberAuthority`（租戶、使用者、工作階段），行為等同現況。
- `knowledge_search.retrieve_authorized_candidates`、`verify_chunks_or_raise` 與 `knowledge_ask.answer_question` 增加選用參數 `authority`；API 不傳，走預設實作。
- `agent_store`：新增 `RunAuthority(run, lease)`，呼叫 1.3 的函式；`P1210` 轉為 `RunCancelled`、`P1211` 轉為 `LeaseLost`，不得被當成「知識服務無法使用」。
- `agent_flow._knowledge` 使用 `RunAuthority`。
- `agent_worker.check_database_login`：登入屬於 `agent_runtime` 時拒絕啟動。

## 3. 部署步驟

1. 停止 API 與 Worker（既有維護視窗要求）。
2. `REVOKE agent_runtime FROM <Worker 登入>`。
3. 執行 `agent-migrate` 升到 0027，再啟動服務。

失敗時交易整筆回滾，仍為 0026；重新授予 `agent_runtime` 即可用舊版 Worker。升級成功後只能向前修正。

## 4. 仍存在的風險

被入侵的 Worker 仍可：

- 持續領取佇列中的新提問（跨租戶），並以提問者身分讀取其有權看的文件。
- 使用 ERP 密鑰簽發任何倉庫的唯讀權杖（第 2 階段處理）。
- 向 Qdrant Token Broker 要求任一租戶的短效唯讀權杖；Broker 只核對系統帳號，不核對執行租約。文件內文仍須經 PostgreSQL 核對才能取得，向量庫的 payload 內容由審查確認。

## 5. 測試（先寫失敗的測試）

- **權限**：Worker 登入讀寫 `users`、`sessions`、`memberships`、`membership_warehouse_scopes`、`documents` 全部 `42501`；呼叫兩個原函式、兩個內部函式與 API 函式皆 `42501`。
- **互斥**：同時具有兩種角色的登入呼叫 API 與 Worker 函式皆被拒；Preflight 遇到這種登入時中止且維持 0026。
- **租約**：錯誤租約、過期、已被接手、已完成 → `P1211`；要求取消 → `P1210`。
- **等價**：同一使用者下，新函式與原函式的結果逐欄相同；停用使用者、登出、移除成員、撤銷文件授權、改版後兩者的錯誤碼或結果也相同。
- **函式內容**：Postflight 核對擁有者、`SECURITY DEFINER`、`search_path` 與完整授權白名單。
- **回歸**：API 搜尋與問答、M2 全鏈、M3 整合與瀏覽器操作、索引工作回歸；中文題庫以最終快照重跑。
