# W5-0025 候選查詢改為只看待處理工作（設計 v2）

- v1（`7190cda`）經 architect 與 security 前置審查皆為 CONDITIONAL PASS（同模型獨立審查（備援），Codex 停用；STATIC，未實測）。審查發現與處置見 [設計審查紀錄](../reviews/w5-0025/DESIGN_REVIEW_LOG.md)。v2 納入全部 P1／P2 與 P3 修正。
- 狀態：**規劃中**，尚未實作。實作後須再做差異審查，本設計審查不能代替對最終 Migration SQL 的審查。

## 1. 問題、目標與成本模型

- 0024 的 `vector_index.list_initial_candidates` 每次輪詢都從最舊的 completed 工作掃起，再以 `NOT EXISTS vector_index.grants` 排除已登錄者，成本隨 completed 總量成長：10 萬筆約 1.6 秒，約 31 萬筆碰到 5 秒 `statement_timeout`（TEST_EVIDENCE 2026-12-08 W5）。
- 目標：每次輪詢的成本**不再隨已登錄的 completed 存量成長**。授權語意不變：候選只是提示，權威檢查仍由 `accept_initial` 在鎖序下處理。
- **誠實的成本模型（architect F1、security F5）**：0025 之後的成本是 O(待處理＋永久不合格)。永久不合格指佇列列對應的授權 epoch 已不符（使用者停用、成員資格、文件、ACL 變更等），因 epoch 嚴格單調（`index_auth_epoch.values_seq`，0013），這些列永遠不會再合格，但 0025 不會自動移除它們。0024 同樣要掃這些列，所以 0025 不會變差。清除功能另立 **W5-0026**（見 §7）。
- 驗收（使用者 2026-12-08）：0025 實測 completed 50 萬與 100 萬筆，每次輪詢耗時不得隨存量明顯增加，並與 0024 數字對照。v2 另加不合格列與佇列流失情境（§6）。

## 2. 風險分流

- 強制條件命中：Transaction／Lock（新增觸發器於 `document_index_jobs`、`vector_index.grants` 寫入路徑）、Concurrency（佇列與登錄競態）、高風險 Migration（百萬筆回填、維護視窗），以及 Registrar 登入閉包（授權邊界）。**Critical**。
- 審查：architect、security-reviewer 前置設計（已完成 v1），實作後差異審查。Codex 停用，由 Claude 唯讀備援，標示「同模型獨立審查（備援）」。

## 3. 設計選項

| 選項 | 內容 | 結論 |
|---|---|---|
| A. 待處理佇列表 | 新表；工作變 completed 時入列，建立任何 grant 時出列；查詢只掃佇列 | **採用**（兩位審查員皆同意） |
| B. 浮動水位 | 記住上次掃到的 `(created_at,id)` | 否決：`created_at` 不是完成或提交順序，較舊但較晚完成的工作會被永遠跳過 |
| C. 熱表布林欄位＋局部索引 | `document_index_jobs` 加 `vector_registered` | 否決：要回寫熱表，與 0015 完成路徑爭同一列，且 `grants` 的 FK 讓已登錄工作的列不能再更新 |

## 4. 設計

### 4.1 佇列表

- `vector_index.initial_candidate_queue(tenant_id uuid NOT NULL, source_parse_job_id uuid NOT NULL, PRIMARY KEY (tenant_id, source_parse_job_id))`，外加 `parse_created_at timestamptz NOT NULL` 只供排序與索引。
- 索引：`(parse_created_at, source_parse_job_id)` 與 `(tenant_id, parse_created_at, source_parse_job_id)`，對應 2x2 分支。
- **建立方式（security F2、architect F4）**：由超級使用者建立後 `ALTER TABLE … OWNER TO agent_vector_owner`（`agent_vector_owner` 對 `vector_index` 沒有 CREATE，0024 Postflight 已斷言）；`REVOKE ALL … FROM PUBLIC`；不授予任何登入或 `agent_runtime` 權限；Postflight 以 `aclexplode` 驗證只有擁有者。
- 只存識別欄位，不含儲存鍵、actor 或內容。
- **膨脹（architect F5）**：每筆工作各一次 INSERT、DELETE。表層設定較積極的 `autovacuum_vacuum_scale_factor` 與 `autovacuum_vacuum_threshold`（實作時依流失測試決定數值並記錄）。

### 4.2 入列與出列觸發器

- 共同約束：觸發函式為 SECURITY DEFINER、擁有者 `agent_vector_owner`、`SET search_path = pg_catalog, pg_temp`、全部名稱加 Schema 前綴、只含固定的 INSERT／DELETE、不讀其他表、無動態 SQL；函式 `REVOKE ALL … FROM PUBLIC`。
- **全部觸發器 `ENABLE ALWAYS`（architect F3、security F1）**：預設的 ORIGIN 觸發器在 `session_replication_role=replica` 下不會觸發，會造成靜默漏入列。Postflight 驗證 `tgenabled='A'`、`tgtype`、`tgfoid`、函式擁有者、`prosecdef`、`proconfig`。
- 入列（兩個觸發器共用同一函式，`INSERT … ON CONFLICT DO NOTHING`）：
  - `AFTER UPDATE OF status ON public.document_index_jobs FOR EACH ROW WHEN (NEW.status = 'completed' AND OLD.status IS DISTINCT FROM 'completed')`。條件寫在 `WHEN`，非完成的狀態更新不會呼叫函式。
  - `AFTER INSERT ON public.document_index_jobs FOR EACH ROW WHEN (NEW.status = 'completed')`。產線沒有此路徑（新工作一律 pending，0012／0014），用來涵蓋 DBA、復原腳本與未來路徑（architect F3、security F4）。
- 出列：`AFTER INSERT ON vector_index.grants FOR EACH ROW` 刪除對應佇列列，**不限 kind、不限 model hash**（architect F2、security F3），與 0024 的 `NOT EXISTS` 一致（DEC-2：模型切換不重登）。
- 鎖序（兩位審查員已確認）：完成路徑與 `accept_internal` 都先對 `document_index_jobs` 列取 `FOR UPDATE`，之後才碰佇列；同一工作的入列與出列無法交錯，沒有取鎖環。觸發器與完成在同一交易，佇列寫入失敗即整筆完成失敗（Fail-Closed）。
- **grants 不會被刪除（Q5）**：`protect_grants` 為 `ENABLE ALWAYS`，擋 UPDATE、DELETE、TRUNCATE（0017），且 `jobs`、`admission`、manifests 以 FK 指向 grants。因此不需要「grant 消失後重新入列」的設計，以測試鎖定。

### 4.3 回填、修復入口與維護視窗

- 0025 沿用 0018–0024 的排空維護視窗（`pg_advisory_xact_lock(1201201)`、`LOCK TABLE … IN ACCESS EXCLUSIVE MODE NOWAIT`、Preflight 排空檢查、單交易）。
- 視窗內順序：DROP 舊函式 → 建表與索引 → 回填 → 建觸發器 → 建新函式 → Postflight。視窗已排空並鎖表，回填與觸發器之間沒有遺漏或重複窗口。
- 回填條件：`status='completed' AND completion_hash IS NOT NULL AND NOT EXISTS (任何 grant)`，**不加 model hash 條件**，與 0024 一致。`INSERT … ON CONFLICT DO NOTHING`。
- 回填期間 `document_index_jobs` 與 grants 處於 ACCESS EXCLUSIVE，等於停機：比照 0024 建索引放寬 `statement_timeout`，並在 TEST_EVIDENCE 記錄 100 萬筆的回填耗時與放寬後的值；升級說明寫明預估停機時間。
- **修復入口（security F1）**：把回填寫成擁有者專用的程序 `vector_index.repair_initial_candidate_queue()`（不授予任何登入），可在之後的維護視窗以超級使用者重複執行，冪等。升級說明規定：資料庫從備份復原、或曾以 replica 角色大量寫入後，必須執行一次。
- **稽核查詢（architect F3）**：`completed AND completion_hash IS NOT NULL AND NOT EXISTS grants AND NOT EXISTS queue` 的筆數必須為 0。O(N)，只供測試、部署檢查與離線稽核，不放在輪詢路徑。

### 4.4 新版查詢函式

- 0024 的函式不是 `CREATE OR REPLACE`。0025 先 DROP，再以**相同簽章**重建，並重新執行 `OWNER`、`REVOKE`、`GRANT EXECUTE` 與 `aclexplode` 白名單（比照 0024 L321-351，security F7）。
- 保留：相同簽章、回傳欄位、唯讀不取列鎖、共享 advisory lock 的取得順序、`hybrid_v1` 檢查、2x2 靜態分支、全部授權 JOIN 與 epoch 條件，以及防禦性 `NOT EXISTS grants`（不分 kind 與 model hash）。
- 改變：驅動表由 `document_index_jobs` 換成佇列；JOIN `document_index_jobs` 時 `(tenant_id, id)` 兩欄都相等；單租戶分支另加 `q.tenant_id = p_tenant_id`；回傳的 `parse_created_at` 取 `document_index_jobs.created_at`，游標比較也以它為準（佇列的副本只用於索引排序，security F3）。
- **閉包檢查擴充（architect F4、security F2）**：受保護物件清單加入佇列表，Preflight 與 Postflight 的數量斷言由 26 改為 27。變異測試：額外對佇列 `GRANT SELECT` 給 Registrar 後，函式回 42501。
- **`agent_runtime` 的 `set_option` 檢查（Q2，納入 0025，security F6）**：只加在 `list_initial_candidates`，**不改** 共用的 `accept_internal` 與 `scope()`（`agent_api` 與既有測試以 `IN ROLE` 建立，加在那裡會誤擋）。條件（與 0015 L301-306 同型）：
  1. 存在 `pg_auth_members` 列滿足 `member = session_user AND roleid = agent_runtime AND inherit_option AND NOT set_option AND NOT admin_option`；
  2. 不存在 `member = session_user AND roleid = agent_runtime AND (set_option OR admin_option)` 的列（涵蓋多個 grantor 列）；
  3. `NOT pg_has_role(session_user, 'agent_runtime', 'SET')`（涵蓋經中介角色取得 SET）。
  - 部署影響：以 `IN ROLE` 建立的 Registrar 登入升級後會 Fail-Closed（42501）。升級說明須寫明並附 GETTING_STARTED 的查核 SQL；GETTING_STARTED「啟動檢查不擋 `IN ROLE`」的說法要更正。
  - `test_m2_05_candidates_postgres.py` 以 `IN ROLE` 建立的測試登入要改成 `GRANT … WITH INHERIT TRUE, SET FALSE, ADMIN FALSE`。
- 既有 Registrar 程式、`request_key` 與游標單調推進行為不變；`_scan` 仍在 `SET TRANSACTION READ ONLY` 內呼叫，因此函式必須維持唯讀，**不在函式內刪除或標記佇列列**。

### 4.5 0024 索引

- `idx_document_index_jobs_completed_created`、`idx_document_index_jobs_tenant_completed_created` 在新函式下不再使用，只會增加熱表寫入成本：0025 **刪除**（architect F5、security F7）。回填由一次循序掃描完成，不依賴它們。
- 保留 `idx_vector_grants_tenant_source_job`，供防禦性 `NOT EXISTS` 與出列觸發器使用。

### 4.6 升級與防重套

- 只做向前 Migration，`.py` 讀取 `.sql` 執行、拒絕 offline mode、`downgrade()` 以例外禁止。
- 防重套：佇列表、任一新觸發器或修復程序已存在即中止；0024 函式必須存在（前置條件）。
- 實作時先 grep 既有測試是否斷言 `vector_index` 觸發器或函式總數，必要時一併更新（architect F4）。

## 5. 審查待決問題的結論

| 問題 | 結論 |
|---|---|
| Q1 永久不合格列 | 0025 不清除；成本模型改寫為 O(待處理＋永久不合格)，驗收加不合格列情境；清除另立 W5-0026 |
| Q2 `set_option` 檢查 | 納入 0025，只加在 `list_initial_candidates`（§4.4） |
| Q3 熱表觸發器 | 可接受：鎖序無環、條件寫在 `WHEN`；量測完成路徑額外延遲 |
| Q4 入列觸發點 | 產線只有 0015 `finish()` 的 UPDATE；另加 INSERT 觸發器與稽核查詢 |
| Q5 grants 刪除 | 不會發生（`protect_grants` ALWAYS 與 FK）；以測試鎖定 |

## 6. 測試計畫（TDD，先紅後綠）

1. Migration：佇列、觸發器、修復程序、新函式存在；`tgenabled='A'`；函式擁有者、`prosecdef`、`proconfig`；ACL 白名單只有擁有者；防重套；`downgrade` 被禁止；0024 兩個索引已刪除。
2. 行為：completed 後入列；任何 kind 的 grant 建立後出列；入列冪等；不合格列不回傳；`session_replication_role=replica` 下完成工作仍入列；清空佇列後執行修復程序可恢復；稽核查詢為 0；grants 的 DELETE／TRUNCATE 仍被拒。
3. **等價性**：同一資料集上 0025 與 0024 的 2x2 分支結果逐筆相同。資料集涵蓋：只有 rebuild grant 的工作、單租戶篩選加游標、不合格列、不同 model hash 的 grant。
4. 競態：完成與登錄並行、Registrar 重複呼叫收斂為 replay。
5. 授權：`agent_runtime` 與 Registrar 對佇列 SELECT／INSERT／DELETE 皆 42501；對佇列額外授權後函式回 42501；`set_option` 矩陣（`IN ROLE`、`SET TRUE`、`ADMIN TRUE`、多 grantor 列、經中介角色取得 SET 皆 42501；`INHERIT TRUE, SET FALSE, ADMIN FALSE` 通過）。
6. 效能（W5 驗收，記錄快取條件）：
   - completed 50 萬與 100 萬筆，待處理量固定，量測每次輪詢耗時並對照 0024。
   - 永久不合格列占佇列 50% 且排在前段時，單次輪詢在 5 秒內並如實記錄耗時。
   - 佇列流失：入列再出列 100 萬筆後，量測空佇列輪詢耗時。
   - 回填 100 萬筆的耗時與放寬後的 `statement_timeout`。
   - 完成路徑的觸發器額外延遲：固定筆數完成呼叫，比較有無觸發器。

## 7. 後續工作（不在 0025 範圍）

- **W5-0026 永久不合格列清除**：擁有者專用、Registrar 不可呼叫的清除函式，只刪除授權 epoch 已不符的佇列列（epoch 嚴格單調，不符即永久）；儲存鍵、attempts 狀態等未證明單調的條件不得作為依據。由維運 CLI 週期呼叫。開始前需要前置審查，並先確認停用後重新啟用時 `auth_epoch` 必定遞增。
