# W5-0025 候選查詢改為只看待處理工作（設計 v4）

- 審查歷程見 [設計審查紀錄](../reviews/w5-0025/DESIGN_REVIEW_LOG.md)（v1～v3，Claude 唯讀備援，同模型獨立審查（備援））。
- v4 依使用者 2026-12-19 指示收斂：範圍以原計畫（PROGRESS「後續工作包 W5-0025」）為準，只納入「不做就會出錯」的審查修正；其他新機制列為 §7 提案，由使用者決定，不在本工作包實作。
- 狀態：**已實作**（`81b45ac`、`f2a7865`、`4699a6a`），功能測試與差異審查完成；§4.5 與 §5 第 5 項的效能量測**尚未完成**（使用者 2026-12-24 決定延後）。

## 1. 原計畫與驗收

- 原計畫：以 Migration 0025 讓候選查詢只看尚未登錄的工作，使成本不再隨 completed 存量成長；並評估固定成本的輪詢頻率。
- 驗收（使用者 2026-12-08）：completed 50 萬與 100 萬筆，每次輪詢耗時不得隨存量明顯增加，並與 0024 數字對照（TEST_EVIDENCE 2026-12-08 W5：每千筆約 15.6 ms，另有約 300～400 ms 固定成本）。
- 授權語意不變：候選只是提示，權威檢查仍由 `accept_initial` 在鎖序下處理。
- 成本模型說明：成本為 O(待處理＋授權已失效而永遠不會登錄的工作)。後者 0024 同樣要掃，0025 不會變差；是否清除列為提案 P1。

## 2. 風險分流

- 強制條件：Transaction／Lock（熱表觸發器）、Concurrency、高風險 Migration（百萬筆回填），以及 Registrar 登入閉包。**Critical**：前置審查已完成，實作後做差異審查。

## 3. 選項

| 選項 | 結論 |
|---|---|
| A. 待處理佇列表＋觸發器 | **採用** |
| B. 浮動水位 | 否決：`created_at` 不是完成順序，較舊但較晚完成的工作會被永遠跳過 |
| C. 熱表布林欄位 | 否決：要回寫熱表，且 grants 的 FK 讓已登錄工作的列不能再更新 |

## 4. 設計

### 4.1 佇列表

- `vector_index.initial_candidate_queue(tenant_id uuid NOT NULL, source_parse_job_id uuid NOT NULL, parse_created_at timestamptz NOT NULL, PRIMARY KEY (tenant_id, source_parse_job_id))`。
- 索引 `(parse_created_at, source_parse_job_id)`、`(tenant_id, parse_created_at, source_parse_job_id)`，對應 2x2 分支。
- 由超級使用者建立後 `OWNER TO agent_vector_owner`、`REVOKE ALL … FROM PUBLIC`，不授予任何登入或 `agent_runtime` 權限。

### 4.2 觸發器

- 觸發函式：放在 `vector_index`（`enqueue_initial_candidate`、`dequeue_initial_candidate`），SECURITY DEFINER、擁有者 `agent_vector_owner`、`SET search_path = pg_catalog, pg_temp`、表名完全限定、只含固定 INSERT／DELETE、`REVOKE ALL … FROM PUBLIC`。
- 入列：`AFTER UPDATE OF status ON public.document_index_jobs … WHEN (NEW.status = 'completed' AND OLD.status IS DISTINCT FROM 'completed')`，`INSERT … ON CONFLICT DO NOTHING`。產線唯一的完成路徑是 0015 `finish()`。
- 出列：`AFTER INSERT ON vector_index.grants` 刪除對應佇列列。
- 兩個觸發器都 `ENABLE ALWAYS`：沿用 0017 保護觸發器的慣例，只是觸發器屬性，不是新機制。產線呼叫路徑都要求 `origin`，replica 只會出現在 DBA 操作或複寫。
- **正確性必要（審查發現）**：出列不限 kind、不限 model hash，與 0024 的 `NOT EXISTS` 一致（DEC-2）；否則只有 rebuild grant 的工作會永遠留在佇列。
- 鎖序：完成路徑與 `accept_internal` 都先對 `document_index_jobs` 列取 `FOR UPDATE` 再碰佇列，沒有取鎖環；觸發器與完成同交易。

### 4.3 Migration 0025

- 沿用 0018–0024 的排空維護視窗：`pg_advisory_xact_lock(1201201)`、`LOCK TABLE … NOWAIT`、Preflight 排空檢查、單交易；`.py` 讀 `.sql`、拒絕 offline、`downgrade()` 禁止；防重套（佇列表已存在即中止）。
- 順序：DROP 0024 函式與兩個 completed 局部索引 → 建表與索引 → 回填 → 建觸發器 → 建新函式 → Postflight。
  - 刪除兩個 0024 局部索引：屬於清理，不是正確性必要。新函式不再使用，留著只增加熱表寫入成本（審查已 grep 確認沒有其他查詢依賴）。
- 回填：`completed AND completion_hash IS NOT NULL AND NOT EXISTS (任何 grant)`。視窗已排空並鎖表，回填與觸發器之間沒有遺漏窗口。比照 0024 建索引放寬 `statement_timeout`，記錄 100 萬筆回填耗時。

### 4.4 新版查詢函式

- DROP 後以相同簽章重建，重新 `OWNER`、`REVOKE`、`GRANT EXECUTE` 並做 `aclexplode` 白名單（比照 0024 L321-351）。
- 保留：簽章、回傳欄位、唯讀、advisory lock 順序、`hybrid_v1` 檢查、呼叫者閉包檢查、2x2 靜態分支、`dij.status = 'completed' AND dij.completion_hash IS NOT NULL`、全部授權 JOIN 與 epoch 條件、防禦性 `NOT EXISTS grants`。
- 改變：
  - 驅動表換成佇列；JOIN `(dij.tenant_id, dij.id, dij.created_at) = (q.tenant_id, q.source_parse_job_id, q.parse_created_at)`。
  - **正確性必要（審查發現）**：`ORDER BY` 與游標一律用 `(q.parse_created_at, q.source_parse_job_id)`。若用 `dij.created_at`，查詢無法走佇列索引，成本會回到 O(佇列)，達不到原計畫目標。
  - 單租戶分支加 `q.tenant_id = p_tenant_id`。
  - **正確性必要（審查發現）**：受保護物件清單加入佇列表（函式本體與 Postflight 兩份；Preflight 斷言 26 筆、Postflight 斷言 27 筆）。否則誤授 Registrar 佇列權限時，零權限閉包檢查不會發現。
- Registrar 程式、`request_key` 與游標行為不變。

### 4.5 固定成本與輪詢頻率評估（原計畫）

- 在 0025 上量測每次呼叫的固定成本（空佇列、少量佇列），對照 0024 的 300～400 ms，並計算目前預設 `POLL_INTERVAL_SECONDS=2.0` 下占用一個資料庫核心的比例。
- 只做量測與建議，結果寫入 TEST_EVIDENCE。若建議調整預設輪詢頻率或改寫閉包檢查，列為提案交使用者決定，不在本工作包修改。

## 5. 測試（TDD，先紅後綠）

1. Migration：佇列、觸發器、新函式存在；`tgenabled='A'`；ACL 只有擁有者；防重套；`downgrade` 被禁止；0024 兩個索引已刪除。更新 `test_m2_05_candidates_postgres.py` 的 head 與索引斷言（L253-255、L275-279）。
2. 行為：completed 後入列；任何 kind 的 grant 建立後出列；入列冪等；0024 階段播種的資料在 0025 回填後可被列出；測試內以唯讀查詢確認「completed、無 grant、不在佇列」為 0（限定有 `index_auth_grant.accepted` 快照的工作：沒有快照的 completed 只會來自超級使用者直接 INSERT，0024 本來就不會列出，與提案 P3 的範圍一致）。
3. 等價性：同一資料集上與 0024 的 2x2 分支結果逐筆相同，涵蓋只有 rebuild grant、單租戶加游標、授權失效的工作。
4. 授權：`agent_runtime` 與 Registrar 對佇列 SELECT／INSERT／DELETE 皆 42501；額外授予佇列權限後函式回 42501。
5. 效能（W5 驗收）：completed 50 萬與 100 萬筆，量測每次輪詢耗時並對照 0024，附 `EXPLAIN (ANALYZE, BUFFERS)` 證明走佇列索引（`test_m2_05_scan_bench_postgres.py` 的 `_explain` 目前讀 0024 SQL，要改成讀 0025 的函式本體）；固定成本量測見 §4.5。

## 6. 審查待決問題的結論

| 問題 | 結論 |
|---|---|
| Q1 授權失效的佇列列 | 不清除，如實記錄成本；清除列為提案 P1 |
| Q2 `set_option` 檢查 | 不在本工作包；列為提案 P2 |
| Q3 熱表觸發器 | 可接受：鎖序無環、條件寫在 `WHEN` |
| Q4 入列觸發點 | 產線只有 UPDATE 路徑；INSERT 觸發器列為提案 P3 |
| Q5 grants 刪除 | 不會發生（`protect_grants` ALWAYS 加上 FK） |

## 7. 提案（不在本工作包，待使用者決定）

| 編號 | 提案 | 來源 | 不做的影響 |
|---|---|---|---|
| P1 | 清除授權已失效的佇列列（擁有者專用函式，只刪 epoch 不符的列） | architect、security 第 1 輪 | 這類工作很多時輪詢會變慢；0024 也有同樣問題 |
| P2 | 0024 閉包檢查補 `agent_runtime` 的 `set_option` 檢查 | W17 F1、security 第 1 輪 | 維持現狀：以部署文件的查核 SQL 補位 |
| P3 | `document_index_jobs` 加 `AFTER INSERT` 入列觸發器 | architect、security 第 1 輪 | 產線沒有直接 INSERT 成 completed 的路徑；只有 DBA 手動寫入時會漏 |
| P4 | 視窗外可執行的佇列修復程序與雙向對帳 | security 第 1 輪、第 2 輪 | 資料庫還原或複寫後若佇列不一致，需要人工處理 |
| P5 | 備份還原流程與 dump／restore 測試 | security 第 2 輪、architect 第 3 輪 | 還原後需人工確認佇列一致 |
| P6 | 佇列 autovacuum 調校、流失測試、觸發器延遲測試 | architect 第 1 輪 | 高流量時佇列可能膨脹，先以量測觀察 |
| P7 | 佇列對 `document_index_jobs(id)` 加 FK（只能參照主鍵，`(id, tenant_id)` 沒有對應唯一約束） | 主代理第 2 輪 | 原表沒有刪除路徑，現況不會產生孤兒列 |
| P9 | `accept_internal`（0021）的閉包清單也加入佇列表 | security 實作審查疑慮 | DBA 誤授 Registrar 佇列權限時，候選查詢會拒絕，但 `accept_initial` 不會；誤授本身可讀到跨租戶的工作識別欄位。屬部署誤授權情境，不是 0025 造成 |
| P10 | 新增 Migration 改寫候選查詢：固定沿佇列索引依序取列、逐筆驗權、取滿即停，並限制單次掃描列數（[問題與選項](issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)） | 2026-12-26 壓力測試 | 待登錄量很大時（實測 100 萬筆 20.3 秒）取第一頁逾時，Registrar 無法開始消化；部署限制無法解除。**2026-12-26 使用者核准，已由 Migration 0028 實作**（[設計](W5-0028-DESIGN.md)）；其中「限制單次掃描列數」未採用，因為提早結束會讓 Registrar 誤判掃描結束 |
| P8 | 部署文件禁止 `pg_restore --disable-triggers`，並提供還原後檢查所有 ALWAYS 觸發器仍為 `A` 的 SQL | security 第 3 輪實測（既有風險，不是 0025 造成） | 以該旗標還原後，0017／0018 既有保護觸發器會被降級，replica 模式下可刪除 grants |
