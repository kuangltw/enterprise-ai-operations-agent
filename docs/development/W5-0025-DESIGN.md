# W5-0025 候選查詢改為只看待處理工作（設計 v3）

- v1（`7190cda`）經 architect 與 security 前置審查皆為 CONDITIONAL PASS（同模型獨立審查（備援），Codex 停用；STATIC，未實測）。審查發現與處置見 [設計審查紀錄](../reviews/w5-0025/DESIGN_REVIEW_LOG.md)。v2 納入全部 P1／P2 與 P3 修正。
- v2（`5faa3a9`）差異覆審兩位皆 CONDITIONAL PASS，第 1 輪發現全部 VERIFIED；v3 納入新發現（修復程序序列化、佇列索引排序、既有測試斷言等）。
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

- `vector_index.initial_candidate_queue(tenant_id uuid NOT NULL, source_parse_job_id uuid NOT NULL, parse_created_at timestamptz NOT NULL, PRIMARY KEY (tenant_id, source_parse_job_id))`，並以 FK `(source_parse_job_id, tenant_id) REFERENCES public.document_index_jobs(id, tenant_id)` 鎖定來源存在。`document_index_jobs` 沒有任何刪除路徑（Migration 與應用程式皆無 DELETE、TRUNCATE、`ON DELETE CASCADE`），FK 只是讓這個事實由資料庫強制，不會產生孤兒列。
- `parse_created_at` 是 `document_index_jobs.created_at` 的副本，供佇列索引排序；查詢以 JOIN 等式保證兩者一致（§4.4）。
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
- **修復入口（security S-F1；v3 依 architect N1、security N1 修正）**：`vector_index.repair_initial_candidate_queue()`，用途是資料庫復原或曾以 replica 角色大量寫入後重新對帳。
  - **自行序列化**：程序開頭 `SET LOCAL lock_timeout`，並以 `pg_try_advisory_xact_lock(1201201)` 取排他鎖，取不到就以例外中止，不等待。完成路徑（0015）與登錄路徑（0018、0021）都先取共享 1201201，因此排他鎖等同強制在沒有寫入者時執行。
    - 理由：在 READ COMMITTED 下，回填的 `NOT EXISTS grants` 快照在語句開始時固定；若與 `accept_internal` 並行，會在出列觸發器刪除後重新插入「已登錄」的列。grants 不可刪，出列觸發器不會再觸發，該列永遠清不掉。security 已在 PostgreSQL 16.15 拋棄式容器重現：無鎖時殘留 1 列，取排他鎖後殘留 0 列。
  - **雙向對帳**：補入缺漏的列，並刪除「佇列中已存在任何 grant」的列。冪等。
  - **權限**：`SECURITY INVOKER`（ACL 出錯時非擁有者也沒有佇列寫入權）、擁有者 `agent_vector_owner`、`REVOKE ALL … FROM PUBLIC`；Postflight 對它與兩個觸發函式都做 `aclexplode` 白名單（只允許擁有者），並斷言 `public`、`agent_runtime` 沒有 EXECUTE。由超級使用者在維護視窗呼叫。
  - 升級說明規定：資料庫從備份復原、或曾以 replica 角色大量寫入後，必須執行一次。
- **稽核查詢（architect F3；v3 改為雙向）**：
  - 缺漏：`completed AND completion_hash IS NOT NULL AND NOT EXISTS grants AND NOT EXISTS queue` 的筆數必須為 0。
  - 多餘：`queue AND EXISTS 任何 grant` 的筆數必須為 0。
  - O(N)，只供測試、部署檢查與離線稽核，不放在輪詢路徑。
- **備份還原（security 疑慮 Q2）**：`ENABLE ALWAYS` 觸發器在 `pg_restore --disable-triggers` 下仍會觸發，還原 `document_index_jobs` 時就會入列，之後 COPY 佇列表資料會撞主鍵。升級說明規定：還原時排除佇列表資料（`--exclude-table-data=vector_index.initial_candidate_queue`），還原後執行修復程序。實際 dump／restore 測試列入 §6。
- 入列 `WHEN` 不需要 `completion_hash IS NOT NULL`：0015 的 `ck_index_job_lease` 規定 completed 必有雜湊（architect 已確認），兩者結果相同。

### 4.4 新版查詢函式

- 0024 的函式不是 `CREATE OR REPLACE`。0025 先 DROP，再以**相同簽章**重建，並重新執行 `OWNER`、`REVOKE`、`GRANT EXECUTE` 與 `aclexplode` 白名單（比照 0024 L321-351，security F7）。
- 保留：相同簽章、回傳欄位、唯讀不取列鎖、共享 advisory lock 的取得順序、`hybrid_v1` 檢查、2x2 靜態分支、全部授權 JOIN 與 epoch 條件，以及防禦性 `NOT EXISTS grants`（不分 kind 與 model hash）。
- 改變：驅動表由 `document_index_jobs` 換成佇列；單租戶分支另加 `q.tenant_id = p_tenant_id`。
- **排序與游標（v3 依 architect N2 修正）**：
  - JOIN 條件為 `(dij.tenant_id, dij.id, dij.created_at) = (q.tenant_id, q.source_parse_job_id, q.parse_created_at)`。副本與原表不一致的列（只有超級使用者能造成）不會被回傳。
  - 四個分支的 `ORDER BY` 與游標比較一律用 `(q.parse_created_at, q.source_parse_job_id)`，讓規劃器以佇列索引有序掃描、`LIMIT` 可提早結束。若改用 `dij.created_at` 排序，必須先 JOIN 整個佇列再排序，成本會回到 O(佇列)。
  - 有 JOIN 等式，回傳的 `parse_created_at` 與原表相同，也滿足 security S-F3「回傳與游標以原表為準」。
  - 驗收：四個分支都以 `EXPLAIN` 證明走佇列索引的有序掃描且 `LIMIT` 提早結束。
- **閉包檢查擴充（architect F4、security F2；v3 依 security N3 更正寫法）**：
  - 函式本體的受保護物件清單（0024 L144-170 的副本）加入佇列表。
  - Preflight 在建表前執行，只能斷言既有的 26 筆；Postflight 斷言 27 筆（含佇列表）。函式本體清單與 Postflight 清單是兩份副本，都要更新。
  - 變異測試：額外對佇列 `GRANT SELECT` 給 Registrar 後，函式回 42501；刪掉函式本體清單中的佇列項目時，Postflight 或測試必須失敗。
- **`agent_runtime` 的 `set_option` 檢查（Q2，納入 0025，security F6）**：只加在 `list_initial_candidates`，**不改** 共用的 `accept_internal` 與 `scope()`（`agent_api` 與既有測試以 `IN ROLE` 建立，加在那裡會誤擋）。
  - 條件依 0015 L301-306，**但只限 `agent_runtime` 這個角色**（security N2）：0015 會拒絕對任何角色持有 set／admin option，這裡刻意縮窄，因為既有測試 `test_m2_05_candidates_postgres.py` L359-368 要求 Registrar 對無關的 probe 角色持有 `SET TRUE` 時仍可呼叫。縮窄不會造成提權：經中介角色取得的成員資格由 0024 的 MEMBER 閉包檢查涵蓋，`SET ROLE` 之後 `role <> 'none'` 也會被拒。
  - 條件：
  1. 存在 `pg_auth_members` 列滿足 `member = session_user AND roleid = agent_runtime AND inherit_option AND NOT set_option AND NOT admin_option`；
  2. 不存在 `member = session_user AND roleid = agent_runtime AND (set_option OR admin_option)` 的列（涵蓋多個 grantor 列）；
  3. `NOT pg_has_role(session_user, 'agent_runtime', 'SET')`（涵蓋經中介角色取得 SET）。
  - 部署影響：以 `IN ROLE` 建立的 Registrar 登入升級後會 Fail-Closed（42501）。升級說明須寫明並附 GETTING_STARTED 的查核 SQL，以及多個 grantor 列時的修正方式（`REVOKE agent_runtime FROM <登入> GRANTED BY <grantor>`）；GETTING_STARTED「啟動檢查不擋 `IN ROLE`」的說法要更正。
  - `test_m2_05_candidates_postgres.py` 以 `IN ROLE` 建立的測試登入要改成 `GRANT … WITH INHERIT TRUE, SET FALSE, ADMIN FALSE`。
- 既有 Registrar 程式、`request_key` 與游標單調推進行為不變；`_scan` 仍在 `SET TRANSACTION READ ONLY` 內呼叫，因此函式必須維持唯讀，**不在函式內刪除或標記佇列列**。

### 4.5 0024 索引

- `idx_document_index_jobs_completed_created`、`idx_document_index_jobs_tenant_completed_created` 在新函式下不再使用，只會增加熱表寫入成本：0025 **刪除**（architect F5、security F7）。回填由一次循序掃描完成，不依賴它們。
- 保留 `idx_vector_grants_tenant_source_job`，供防禦性 `NOT EXISTS` 與出列觸發器使用。

### 4.6 升級與防重套

- 只做向前 Migration，`.py` 讀取 `.sql` 執行、拒絕 offline mode、`downgrade()` 以例外禁止。
- 防重套：佇列表、任一新觸發器或修復程序已存在即中止；0024 函式必須存在（前置條件）。
- 實作時先 grep 既有測試是否斷言 `vector_index` 觸發器或函式總數，必要時一併更新（architect F4）。已知：`test_vector_metadata_postgres.py` L33 在自己的資料庫直接執行 0017 SQL，斷言 grants／jobs 的 ALWAYS 觸發器為 4，不受 0025 影響（實作時實跑確認）。
- **既有 0024 測試需要更新（architect N3）**：`test_m2_05_candidates_postgres.py` L253-255 斷言 head 為 `0024_vector_initial_candidates`，L275-279 斷言 0024 兩個 completed 索引存在且數量為 3，0025 後兩者都會失敗。更新斷言，但保留「升級保留既有資料」的測試意圖，並比照 L225-250 新增「0024 階段播種 → 0025 回填後可列出」的升級測試。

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
2. 行為：completed 後入列；任何 kind 的 grant 建立後出列；入列冪等；不合格列不回傳；`session_replication_role=replica` 下完成工作仍入列；清空佇列後執行修復程序可恢復；人工塞入「已有 grant」的佇列列後，修復程序會刪掉它；雙向稽核皆為 0；副本與原表 `created_at` 不一致的列不回傳；grants 的 DELETE／TRUNCATE 仍被拒。
   - 修復程序並行：持有共享 1201201 的交易進行中時，修復程序取不到排他鎖而中止，且反向稽核為 0。
   - 備份還原：以 `--exclude-table-data` 排除佇列資料進行 dump／restore，還原後執行修復程序，雙向稽核為 0。
   - 升級：0024 階段播種的資料在 0025 回填後可被列出；既有 0024 測試的 head 與索引斷言更新後通過。
3. **等價性**：同一資料集上 0025 與 0024 的 2x2 分支結果逐筆相同。資料集涵蓋：只有 rebuild grant 的工作、單租戶篩選加游標、不合格列、不同 model hash 的 grant。
4. 競態：完成與登錄並行、Registrar 重複呼叫收斂為 replay。
5. 授權：`agent_runtime` 與 Registrar 對佇列 SELECT／INSERT／DELETE 皆 42501；Registrar 與 `agent_api` 呼叫修復程序皆 42501；對修復程序 `GRANT EXECUTE TO PUBLIC` 的變異會讓 Postflight 中止；對佇列額外授權後函式回 42501；`set_option` 矩陣（`IN ROLE`、`SET TRUE`、`ADMIN TRUE`、多 grantor 列、經中介角色取得 SET 皆 42501；`INHERIT TRUE, SET FALSE, ADMIN FALSE` 通過）。
6. 效能（W5 驗收，記錄快取條件）：
   - completed 50 萬與 100 萬筆，待處理量固定，量測每次輪詢耗時並對照 0024；四個分支附 `EXPLAIN (ANALYZE, BUFFERS)`。
   - 永久不合格列占佇列 50% 且排在前段時，單次輪詢在 5 秒內並如實記錄耗時。
   - 佇列流失：入列再出列 100 萬筆後，量測空佇列輪詢耗時。
   - 回填 100 萬筆的耗時與放寬後的 `statement_timeout`。
   - 完成路徑的觸發器額外延遲：固定筆數完成呼叫，比較有無觸發器。

## 7. 後續工作（不在 0025 範圍）

- **W5-0026 永久不合格列清除**：擁有者專用、Registrar 不可呼叫的清除函式，只刪除授權 epoch 已不符的佇列列（epoch 嚴格單調，不符即永久）；儲存鍵、attempts 狀態等未證明單調的條件不得作為依據。由維運 CLI 週期呼叫。開始前需要前置審查，並先確認停用後重新啟用時 `auth_epoch` 必定遞增。
  - **啟動門檻（architect 建議）**：符合任一條件就開始 W5-0026：佇列中永久不合格列超過 5 萬筆，或正式環境單次輪詢耗時超過 2 秒。0025 附一條只供維運使用的觀測查詢（佇列總數與 epoch 已不符的筆數），寫進升級說明。
