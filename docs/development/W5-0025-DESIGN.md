# W5-0025 候選查詢改為只看待處理工作（設計草案 v1，待前置審查）

## 1. 問題與目標

- 0024 的 `vector_index.list_initial_candidates` 每次輪詢都從 `(created_at, id)` 最舊的 completed 工作掃起，再以 `NOT EXISTS vector_index.grants` 排除已登錄者。成本隨 completed 總量成長（O(N)）：10 萬筆約 1.6 秒，約 31 萬筆碰到 5 秒 `statement_timeout`（見 TEST_EVIDENCE 2026-12-08 W5）。
- 目標：每次輪詢成本為 O(待處理量)，不隨已登錄存量成長；**授權語意不變**：候選仍只是提示，權威檢查仍由後續 `accept_initial` 在鎖序下處理。
- 驗收（使用者 2026-12-08）：0025 實測 completed 50 萬與 100 萬筆，每次輪詢掃描耗時不得隨存量明顯增加，並與 0024 數字對照。

## 2. 風險初評（AGENTS.md 分流）

- 強制條件命中：PostgreSQL Transaction／Lock（新增觸發器於 `document_index_jobs`、`vector_index.grants` 寫入路徑）、Concurrency／Idempotency（佇列與登錄競態）、高風險 Migration（回填既有資料、維護視窗）。另涉 `agent_vector_registrar` 登入的閉包檢查（授權邊界）。
- 加分：Migration +2、規格曾有模糊處（觸發點的選擇）+2 → 合計 ≥4。**Critical**：需 architect 與 security-reviewer 前置設計審查後才實作。
- 審查者：Codex 停用，依全域規則由 Claude 唯讀備援執行，標示「同模型獨立審查（備援）」。

## 3. 設計選項

| 選項 | 內容 | 結論 |
|---|---|---|
| A. 待處理佇列表 | 新表 `vector_index.initial_candidate_queue`；工作變 completed 時入列，建立 initial grant 時出列；查詢只掃佇列 | **建議** |
| B. 浮動水位 | 記住上次掃到的 `(created_at,id)`，下次從那裡開始 | 否決：`created_at` 不是提交順序，較舊但較晚提交的工作會被永遠跳過（漏登錄） |
| C. 在 `document_index_jobs` 加布林欄位＋局部索引 | 以 `WHERE status='completed' AND NOT vector_registered` 局部索引 | 備選：要改既有熱表欄位與其 Migration 約束；觸發器與 A 相同，且回寫該表會與 0015 的完成路徑爭鎖 |

## 4. 建議設計（選項 A）

### 4.1 資料結構

- `vector_index.initial_candidate_queue(tenant_id uuid, source_parse_job_id uuid, parse_created_at timestamptz, PRIMARY KEY (tenant_id, source_parse_job_id))`，加索引 `(parse_created_at, source_parse_job_id)` 與 `(tenant_id, parse_created_at, source_parse_job_id)` 對應 2x2 分支。擁有者 `agent_vector_owner`，不授予 `agent_runtime`、Registrar 任何表權限（與 0024 一致，仍只經 SECURITY DEFINER 函式存取）。
- 佇列只存識別欄位，不含儲存鍵、actor、內容。

### 4.2 入列與出列（觸發器）

- 入列：`AFTER UPDATE OF status ON public.document_index_jobs`，當 `NEW.status='completed' AND OLD.status IS DISTINCT FROM 'completed'` 時 `INSERT … ON CONFLICT DO NOTHING`。SECURITY DEFINER、固定 `search_path`、由擁有者建立。
- 出列：`AFTER INSERT ON vector_index.grants`（`kind='initial'`）刪除對應佇列列。`NOT EXISTS grants` 判斷**不以 model hash 限定**（沿用 0024 DEC-2：模型切換不重登），故任何 initial grant 都出列。
- 觸發器與既有完成路徑在同一交易內，無額外網路或鎖等待；佇列寫入失敗會讓整個完成交易失敗（Fail-Closed，不會出現「已完成但永不入列」）。

### 4.3 回填與維護視窗

- 0025 沿用 0018–0024 的排空維護視窗（`pg_advisory_xact_lock(1201201)`、`LOCK TABLE … NOWAIT`、單交易）。視窗內以一次 `INSERT … SELECT` 把「completed 且無任何 grant」的既有工作寫入佇列，之後才建立觸發器；視窗已排空其他連線，因此回填與觸發器之間沒有遺漏窗口。
- 回填的資料量在百萬級時需要放寬 `statement_timeout`（比照 0024 建索引做法），並於 TEST_EVIDENCE 記錄 100 萬筆回填耗時。

### 4.4 查詢函式

- `list_initial_candidates` 保留相同簽章、相同呼叫者閉包檢查、相同 2x2 分支與全部授權 JOIN／epoch 條件；只把驅動表由 `document_index_jobs` 換成佇列（`JOIN document_index_jobs` 取回 completed 與 `completion_hash`）。
- 佇列列若對應工作已不合格（授權撤銷、帳號停用等）不會自動出列，因此仍會被每次輪詢掃到：成本為 O(待處理＋永久不合格)。永久不合格列是否需要「冷卻欄位」（例如 `next_scan_at`）列為**審查待決問題 Q1**。
- 既有 Registrar 程式、`request_key` 與 cursor 單調推進行為不變。

### 4.5 對 0024 檢查的補強（原 W17 F1）

- 0024 的登入閉包檢查沒有檢查對 `agent_runtime` 的 `set_option`。0025 在重建函式時補上並以測試覆蓋；是否納入此工作包為**審查待決問題 Q2**（會讓部署文件的查核 SQL 變成程式強制）。

### 4.6 升級與回滾

- 只做向前 Migration，`.py` 讀取 `.sql` 執行，`downgrade()` 以例外禁止（沿用慣例）。
- 防重套檢查：佇列表、觸發器、新版函式已存在則中止。

## 5. 審查待決問題

- Q1：永久不合格的佇列列要不要出列或加冷卻？若不處理，大量停用帳號的租戶是否會讓成本重新隨存量成長？
- Q2：是否在 0025 一併補 `agent_runtime.set_option` 檢查？
- Q3：觸發器放在 `document_index_jobs` 熱表上，對 0015 完成路徑的鎖與延遲影響是否可接受？
- Q4：入列觸發點是否漏掉「未經 UPDATE status 就直接 INSERT 成 completed」的路徑（例如重試或對帳程式）？
- Q5：回填之後若 `grants` 被刪除（管理操作）是否需要重新入列？目前 `protect_grants` 禁止刪除，需審查者確認。

## 6. 測試計畫（TDD，先紅後綠）

1. 單元／Migration：0025 套用後佇列、觸發器、新函式存在；防重套；`downgrade` 被禁止。
2. 行為：completed 後入列；建立 initial grant 後出列；重複入列冪等；不合格列不回傳；2x2 分支結果與 0024 在同一資料集上**逐筆相同**（等價性測試）。
3. 競態：完成與登錄並行、回填與觸發器邊界（維護視窗內）、Registrar 重複呼叫。
4. 授權：Registrar 登入無法直接讀佇列；閉包檢查全部案例沿用 0024 矩陣並新增 `set_option`（若 Q2 納入）。
5. 效能（W5 驗收）：建 50 萬與 100 萬筆 completed、其中待處理量固定，量測每次輪詢耗時，對照 0024 數字。
